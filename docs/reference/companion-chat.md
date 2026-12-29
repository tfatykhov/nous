# Companion chat: the client format

For someone who writes a client (web or Android) for the owner's chat. The owner's private Telegram chat and the
companion app share the same sessions. The server handles these reads in `nous/api/owner_chat.py` and
`nous/api/chat_history.py`. See the routes in [rest-api.md](rest-api.md) (`/conversation/*`).

## Appearance on the web

Open Appearance in the top bar. Same as device follows the browser, even while the page is open.
Light and Dark stay fixed. The browser remembers the choice locally and applies it before the chat loads.
If storage is blocked, the choice lasts for the page. A named card theme applies only inside that card.
Arrow keys apply the next or previous choice without closing the menu. Enter, Space, clicking a choice
or Escape closes the menu and returns focus to Appearance. Clicking outside the menu closes it too.

## The switch

`NOUS_COMPANION_CHAT_ENABLED` (default off). Every route needs the owner's or the login proxy's secret, or the device
token (`X-Nous-Device-Token`) of a paired phone the owner has allowed (Integrations, Devices, "Chat with Nous").
That permission is off for every phone, those paired earlier included; pairing never switches it on, a phone paired again
starts without it, and only the owner's page sets it. The checks run in this order, whatever the switch says, and every
refusal is `{"error": {"code", "message"}}`:

- no proof at all, a secret that does not match, a device token of more than 200 characters, or any device token while
  `NOUS_A2UI_ENABLED` is off: 403 `OWNER_PROOF_REQUIRED`;
- a device token that no live device holds (revoked, unpaired, not a token): 403 `DEVICE_TOKEN_REJECTED`: forget the
  pairing, as for the card routes;
- a paired phone that is not allowed: 403 `DEVICE_CHAT_NOT_ALLOWED`: clear the conversation, keep the pairing and the
  cards, and show the `message`;
- the token could not be looked up: 503 `PROOF_NOT_CHECKED`, no `Retry-After`: as any 5xx, try again after a moment.

Except for raw uploads, a POST with only the proxy's secret also needs `Content-Type: application/json`, even with no body (Stop, New chat):
else 415 with a text in `error` (the one refusal that is not coded; a phone never gets it).

After these checks, with the switch off, every `/conversation` and `/updates` route answers 404 `CHAT_OFF` and keeps no new message. On,
messages are kept for a year; what is older is deleted by a daily sweep (at start, then every 24 hours), which also runs while the switch is off. What the
owner writes in Telegram while it is off is another conversation and never shows up here. Other errors have the shape
`{"error": {"code", "message"}}`; a 5xx can have any body.

A reply that is running when the chat is switched off still finishes and is kept: a client reads it when the chat is on
again. Nothing tells a client when that is: offer a button that reads again.

## The message

| Field | Meaning |
|---|---|
| `id` | Whole number (up to 64 bits). Messages are ordered by it. |
| `role` | `user`, `assistant` or `new` (a "new chat" marker with no parts). With `updates=1`, also `result` (a link to a background result). |
| `origin` | `telegram`, `companion` (the web page) or `phone` (a paired phone): where it was written. A reply has the origin of the message it answers. A result has origin `background`. |
| `status` | `done`, `running`, `stopped`, `failed` or `interrupted` (a reply that was cut off, for example by a restart, or because the owner switched the chat off for the phone that asked, or revoked it; `stopped` is only for Stop). |
| `reply_to` | On a reply, the `id` of the message it answers; else null. |
| `client_id` | On a user message and a `new` marker, the `client_id` it was sent with; null when there was none. |
| `session` | The id of the session it belongs to; null on a `new` marker or a `result` link. |
| `at` | When the message was accepted (ISO 8601 with an offset). A reply has the time of its question, also when it had to wait. |
| `activity` | While `status` is `running`: `{"state": "waiting" \| "thinking" \| "writing" \| "tool", "tool"?: name}` (`tool` only for state `tool`, with `other` for an unknown name); else null. |
| `steps` | Reply progress as described below. Null while queued, on old messages and when no steps remain. |
| `parts` | The message itself, in reading order. |

A restart of the server does not end a session: when it goes on, Nous still knows what was said in it.
Nous remembers a streamed reply as the reader saw it: all its text, also what came before a tool, and one line at the end when it broke off.

Every field is always there; one without a value is null, and `parts` may be empty. A reply that breaks off (`stopped`,
`failed`, `interrupted`) keeps the parts it had, up to the last few seconds. A "new chat" marker, and a reply with a
card that was closed since:

```json
{"id": 40, "role": "new", "origin": "telegram", "status": "done", "reply_to": null, "client_id": null,
 "session": null, "at": "2026-01-05T09:00:00+00:00", "activity": null, "steps": null, "parts": []}
{"id": 42, "role": "assistant", "origin": "companion", "status": "done", "reply_to": 41, "client_id": null,
 "session": "5f0c...", "at": "2026-01-05T09:00:04+00:00", "activity": null, "steps": null, "parts": [
  {"type": "text", "text": "Here is the week:"},
  {"type": "surface", "surface_id": "nous:chat:micro_app:ab12cd", "title": "Week 2", "kind": "micro_app",
   "state": "closed", "message": "This was answered or closed."}]}
```

Parts, each with a `type`:

- `{"type": "text", "text": string}`
- `{"type": "chart", "chart": object}` for clients that request [charts](#charts).
- `{"type": "image" | "video" | "file", "id", "name", "media_type", "size", "width", "height", "caption"}`
  for clients that request [files](#files).
- `{"type": "surface", "surface_id", "title", "kind", "state", "message"?}`: a card or app the reply showed.
  `title` may be empty. `kind` is an open list: `micro_app` is an app, any other value, also an unknown one, is a card.
  `state` is `open`, or `closed` with `message`, a plain sentence to show in its place.

Rules for parts:

- Parts are only added at the end and keep their position, so the position in `parts` is the identity of a part.
- The last text part of a running reply grows. Replace what you hold for the part with what you read.
- A part of a type you do not know: show one plain line for it. A surface part without `state` counts as open.
- Only a message with status `running` can still change. In any other message one thing can: the `state` of a card or
  app is as it was when the page was read. Each answer also has `open_surfaces`: the ids of all cards and apps that are
  open now, wherever they are shown. A card you hold as `open` that the newest answer of the loop does not name was
  closed: show "This is no longer available.", or read a message with it again (`after` = its `id` - 1, `limit` 1, no
  `seen`) for the sentence in `message`. Go by the answers of the loop only: a page of older messages can come in late.
  When the newest answer has no `open_surfaces`, no card counts as closed for lack of a list: only a part read with
  `state` `closed` is. Work this out anew with every answer and do not store it. A read that waits ends when a card is
  closed. The card stream (`/a2ui/stream`) is needed only to draw the open cards. A `deleteSurface` there does not close
  the part: a card that is replaced gets one too, followed by its `createSurface`, and stays in the list.
- A card can be in several messages, once in each: `title` is as old as the message, the card shows what it is now.

The text of a reply is Markdown: headings, bold, italic, code, code blocks, flat bullet and numbered lists, and links. A
client that draws tables sends `tables=1` on every read, including older pages. This preserves Markdown tables in
assistant text. With any other value or no parameter, the server converts them to lists, with `–` for an empty cell.
Tables inside code blocks stay as written. A table has a header followed by a matching row of dashes and optional
alignment colons. Outside pipes are optional. A backslash before a pipe makes it part of the cell. Keep extra cells and
empty positions, and draw a short row to the end of the header. While streaming, hold back only a final group of
pipe-led lines that has yet to form a table. Show all remaining text at the end. See [table
examples](../../tests/fixtures/chat/tables.json). A numbered list starts with the number of its first line. Other marks
can still occur (nested lists): show them as written, never drop them. The text of a `user` message is not
Markdown: show it as it was typed.

**Copy reply** sits before Details or beside the time on a finished reply. Join its plain text and web media
titles and addresses in order with blank lines. Separate table cells with tabs. Omit steps, times, files, charts
and cards. Hide Copy when nothing remains.

**Read aloud** sits beside Copy reply on a finished reply and says Stop while it reads. Press it to read that reply.
With Deepgram available the button also appears as Nous writes, once a sentence is ready. The device voice waits
for the finished reply. Text before a tool stays in the reply. Thinking, steps and suggestions are never spoken.
[Examples](../../tests/fixtures/chat/spoken.json) shared by clients give the exact texts, one per paragraph, heading or
list item.

- Read prose without its marks, numbered items with their number, and code inside a sentence. Put a space for each emoji (the
  list is in `markdown.ts`) and join spaces to one. Say a link by its name, and “Link” for a bare address.
- Announce what only the screen shows: “Table on screen.”, “Chart on screen.”, “Card on screen.”, “Code on screen.”, the
  same one twice in a row only once. A code block named `text`, `txt`, `markdown`, `md`, `email` or `mail` is read as
  words. One without a name is code here, whatever its look. Skip files, pictures, web media, steps and next steps.
- Hide the button when only announcements would remain.
- Device voice is the default and fallback. It reads locally using an English voice installed on the device.
  If none is available the reader says so. For local speech on Android, use the Nous app. A browser on Android can
  use Deepgram but cannot guarantee a local voice.
- Choose Read aloud voice in Settings under Heartbeat, alerts and companion, then Companion app. The choice applies
  to every device. When Deepgram reads a reply manually or automatically, Nous sends the speakable reply text to
  Deepgram with model improvement switched off. Try it sends only a fixed sample. The client sends a reply ID and
  piece number to Nous. The server checks chat permission and uses the same visible parts as the conversation.
- Under Voice model, browse Flux or Aura-2. Try it previews a voice without changing the selection. Choose a voice
  to save it. To use an English voice outside the list, enter its full name under Another voice, for example
  `flux-sienna-en` or `aura-2-orion-en`, then press Use voice. Switching models keeps the same stored key.
  The daily estimate uses the saved voice and Deepgram's [pay-as-you-go rates](https://deepgram.com/pricing).
  Actual charges can vary with the plan, previews and model changes. The limit counts characters across models.
- The server numbers sentences in order, using the same cuts while writing and after saving, even for stopped or
  failed replies. A period at the edge of incoming text waits for whitespace or a boundary so a decimal or link
  can finish. Unfinished tables, fenced blocks and link labels wait too. A complete sentence before the first
  pipe stays prose even if a later separator turns the rest of its line into a table. A tool ends the current paragraph.
  Long sentences are cut between words where possible. The first piece is at most 160 characters and later pieces
  are at most 500. On manual live playback failure the web player waits for the final text before using the device voice.
- The owner can store, replace or remove the key and change the daily character limit. The key is write only and
  sealed with the host credential file. The limit defaults to 10,000 characters per UTC day across devices. Samples
  count too. Nous counts a piece when requesting audio, refunds explicit provider refusals and keeps the charge
  for a cancelled request. The web player requests up to three pieces ahead
  of playback, because a long sentence can take longer to make than a short one to play. Both ends keep audio in
  memory.
- Stop, leaving the chat, hiding the page and playing other media end playback and cancel pending work. For manual
  reading, if a piece fails the web player uses the installed voice from that piece, or from the beginning if it cannot get the remaining
  words. It never starts cloud speech as a fallback for a missing device voice.

**Read replies aloud on the web.** With Deepgram selected, the switch above the message field lets you hear
the answer to your next message without another press. It starts off. The browser remembers the choice on this
device. Automatic speech counts toward the same daily limit.

- Only the latest send in this tab can start speech. Sending again, pressing a next step or answering a quick card
  counts as a new send. Regular sends match by client ID and reply relationship or the returned reply ID. Steps
  and cards require the ID returned by a successful press. Reloading the page forgets every pending reading.
- Reading starts once on a ready sentence or a finished answer. Stop ends that reading. A new send with the
  switch on ends any reading. New chat or turning the switch off cancels the wait. Turning the switch off
  leaves manual reading alone.
- Changing screens or hiding the page stops playback. If the first fresh chat page back shows that the reply
  is already ready or finished, it stays silent. If still waiting, the page may read it later. When supported,
  the browser requests a screen wake lock for up to five minutes while waiting and through playback.
- Automatic speech never falls back to another voice. The reader skips a reply when the choice has not loaded,
  other media is playing in chat, or the turn ended unsuccessfully. A blocked or unavailable voice leaves
  manual Read aloud available. Browser permissions and power settings can still prevent playback.

**In the Android app** the switch "Read replies aloud" stands above the message field too. It follows the same rules,
except that the app may also use the device voice: when Deepgram is not chosen, once the reply has finished, and when
Deepgram fails or its daily limit is reached.

**Quotes.** A line of a quote has up to three spaces, `>`, and at most one space that belongs to the mark. Lines in a
row are one quote, a bare `>` separates its paragraphs, and a line without `>` ends it, and with it a code block inside.
A quote holds all of the above and further quotes, four deep; beyond that the mark is text. Not a quote: `>=` at the
start, and a single line that is only a figure (`> 100`, `> 5 %`). Only the chat has quotes: on a card `>` stays as written.
[Copy on the outer quote](../../tests/fixtures/chat/quotes.json) waits for it to finish and copies plain text
with paragraph breaks, list items on separate lines and link addresses after their labels.

**Text blocks.** A code block is words to use elsewhere, such as a drafted message, when its language is `text`, `txt`,
`plain`, `plaintext`, `markdown`, `md` or `email`, or when it has none and a line is longer than 80 characters. A tab, a
box-drawing character or two spaces between words in any line make it code, but not two spaces after `.`, `!`, `?` or
`:`. The web chat draws it in the reading font with no Markdown read inside. Lines wrap in both kinds, except in a block
with such aligned content. Both have a Copy button, which waits until the block is complete. While a block without a language is
still being written it is drawn as text until something in it says code, so it changes its look once at most.

## Files

Send `files=1` on every read of `/conversation/messages`, including older pages. Without that exact value, each
attachment from Nous becomes a single text part saying `Picture: <name>`, `Video: <name>` or `File: <name>`.
The server saves the part as soon as it keeps a copy. An app turn attaches the file here by default, even without a
Telegram bot. For a Telegram send in the owner's chat, Telegram receives the original delivery first. If only the
copy fails, the reply says `Sent to Telegram: <name>` and the original stays in place.
With `files=1` a user message has the owner's text, if any, followed by the pictures and documents in the order sent.
This includes attachments received from the owner's Telegram chat. A failed Telegram copy leaves the old line
in its place. Without `files=1`, the owner's message stays one text part with a line for each attachment
(`Picture` or `File: <name>`).

The `id` is a random UUID string. Use `name` for display and `size` in bytes for the size label. `media_type`
comes from the bytes. Use the caption for the description, or the name when the caption is null. Reserve the
picture's width and height in pixels. Documents have null dimensions.

A video can also have `"preview": true` and `"seconds": 84`. Its dimensions describe the video after rotation.
Reserve that shape, show the duration as 1:24 and read it as “1 minute 24 seconds”. Use
`GET /conversation/files/{id}?preview=1` with the same proof to fetch the JPEG poster, at most 1280 pixels
on either side. Wait for Play before fetching the video. A missing preview returns 404 and does not mean
the video is gone. Without a preview, use the original video with native controls and reserve 16:9 if the
dimensions are unknown. See the [shared cases](../../tests/fixtures/chat/files.json).

Audio keeps `"type": "file"` and is told by its `media_type`: `audio/mpeg` (MP3), `audio/mp4` (M4A), `audio/wav`,
`audio/ogg` (Vorbis, Opus or FLAC in Ogg) or `audio/flac`. Play these five in place of the file row, with Play, the
description, the position and Save. Load nothing before Play, and pause any other audio or video in the chat when one starts.
When playing fails, say “This audio cannot be played here.” and keep Save. A client that does not play audio shows the file
row. Copies kept before audio was recognised stay `application/octet-stream`, as does any other kind of audio.

Fetch `GET /conversation/files/{id}` with the same proof as for messages. Chat must be on. PNG, JPEG, GIF,
WebP, MP4, WebM and the five kinds of audio open inline. Byte ranges allow seeking. Use `?download=1` to save a copy. Downloads always
use `application/octet-stream`, including PDF, SVG and HTML. The server sends a UTF-8 filename, `nosniff`,
`Content-Security-Policy: sandbox; default-src 'none'` and `Cache-Control: private, max-age=31536000, immutable`.
An unknown, expired or other agent's file returns 404. Show “No longer kept” in place of the attachment.

Migration 163 adds `heart.chat_files`. The `nous` service stores immutable copies under their ids in
`/var/lib/nous/chat-files` on the private `nous-chat-files` volume. Keep this volume with the database when
moving the installation. The daily message sweep removes copies after 365 days and trims each agent's files
oldest first to 2 GiB, skipping running replies. [Copies from background work](#files-from-background-work)
go before files of the chat. It also makes previews for older videos. The JPEG beside
each video counts toward the limit and goes away with the video. The file size in chat still describes
only the original. The sweep gives unmatched rows and files a day before removal.
The separate `screens` directory holds [pictures of a computer](#pictures-of-what-nous-sees) and has its own retention.

### Uploading

1. Send one raw file per `POST /conversation/files` using the same proof as for messages. Set `Content-Type`
   (use `application/octet-stream` if unknown) and `X-Nous-Filename` (UTF-8, percent-encoded as by
   `encodeURIComponent`, spaces as `%20`). This header is required even through the login proxy. Use the bytes
   directly, without multipart or base64. A phone's permission is checked again after the body arrives.
2. A 201 returns `{"id","type","name","media_type","size","width","height"}` as in the file part. The name is
   cleaned and the server identifies the content from the bytes. Use the returned id in the message. Migration
   164 lets the row wait without a message. The daily sweep removes unused uploads over a day old.
3. Keep the other files and draft on failure. Empty files or missing headers return 400. The byte limits
   are 20 MiB per JPEG, PNG, GIF or WebP, 32 MiB per PDF and 1 MiB per UTF-8 text or code file.
   Oversized files return 413 `TOO_LONG` and unsupported types return 415 `UNSUPPORTED`. Each agent can have
   20 waiting uploads. At capacity a successful upload replaces the oldest waiting file. To protect other files
   in the same draft, send their ids in `X-Nous-Draft-Files` (up to four ids, comma-separated without spaces).
   Files already linked to messages are never replaced. With `NOUS_ATTACHMENTS_ENABLED` off, uploading or sending attachments
   returns 404 `ATTACHMENTS_OFF`.
4. Only the model receives a reduced, upright picture when needed. The longest edge is at most 1,568 pixels.
   Baseline JPEG input is capped at 210 million pixels and decoded at reduced resolution. Progressive JPEG
   and the other formats are capped at 50 million pixels. Stored copies retain the original bytes.

## Newer servers and older clients

The format only grows: nothing is renamed or removed. Fields and values are added, so an old client must not break on
them:

- Ignore any field you do not know. `rev` is a text with no meaning for a client: only give it back as `seen`.
- Show an unknown `role` or `origin` as a plain message, an unknown `status` as a finished one, and an unknown activity
  `state` as "working".
- A 404 without the code `CHAT_OFF`, or a 405, is no answer of the chat (a proxy gives one while the server restarts):
  treat it as a lost connection, in the loop (step 7 of Reading) and for a message, which stays and can be sent again.
  Only `CHAT_OFF` means switched off. A client that has never had an answer of the chat may keep the way to it hidden
  (the server can be older than the chat), but asks again from time to time.

## Quick questions

Send `cards=1` on every read for a `card` part. Other clients and Telegram get the question, fields and numbered
buttons as text. See [the shared examples](../../tests/fixtures/chat/cards.json) for exact parts, requests and answers.
These questions appear only in the reply. They have no surface, alert or approval authority.

For open questions put “Quick question” above the title in muted text, on the page with a thin rounded border, no shadow and equally styled outline buttons.

Render the title, optional text, labels and options as plain text. A card has one to four buttons and up to four
fields. Use the supplied ids for the button and field keys. Initialize fields from `start` when present. A text value
is one nonblank line of up to 200 characters, a date is `YYYY-MM-DD`, a choice is one zero-based index, and ticks are
an array of distinct zero-based indices, possibly empty. Submit every field, with no other message parameters.

```json
{"card":{"message":3,"id":"00000000-0000-4000-8000-000000000001","button":"b1","values":{}}}
```

POST this body to `/conversation/messages`. The server writes a complete user message in the current session using
the stored question and labels. A 202 returns the reply id, including on an identical retry while open. A different
answer gets 409 `CARD_ANSWERED`. An expired question gets 409 `CARD_CLOSED`. A missing or mismatched card gets
404 `NO_CARD`. Keep the form and its values on 429 `BUSY`, 503 `NOT_SAVED` or a lost response.

Only `state: open` accepts answers. Keep the question title when the form closes or receives an answer. Put the
status on the line below the title. At `open_until` (24 hours after creation) show “No longer open” locally, just
as for `closed`. For `answered`, show “Answered” followed by the button label in `answer`. An incremental read
can contain only the owner's message. Match its reserved `client_id` of `card:<uuid>` to the held question and use
the text part's `answer` as the label. This also supersedes local expiry.

## Offline pages

A surface of kind `page` starts with a title, summary and Open button. The companion keeps one page open at a time.
Reloading returns to the summary. Unsupported browsers show the summary and a browser hint. The
Android app opens the page on its own screen ([F097](../features/F097-android-companion.md), section 7.8).
The page receives data from its companion. It can propose a question for the owner to send. It cannot invoke actions.

Both page approval buttons use the ordinary `approval.choose` action. Opening a page sends no chat message.
The page replaces the approval in the original reply, including when the owner approves it from the card list
or another device. A live read can return `reset` to refresh a completed reply behind its cursor. Without a
matching reply the page stays in the list. Later updates follow the usual rule for a repeated surface.
For a page proposed in chat, including Telegram, choosing a card instead sends a suggested owner message
with the stored title if app chat is enabled and the caller has chat permission. The server uses the current
session or starts a new one. The approval ID identifies the message across retries. A busy chat or a failed
save leaves the approval open. For background pages and callers without chat, the choice closes the approval
and reports that the page will stay closed.

### Questions from pages

Show the question capability below the reads when the frame has `asks: true`. Include `ask` in `init.can`
only for that frame and a caller with chat access. A press in the page can call `nous.ask(text)` and receive
a promise for `{text, more}`. Queries and questions share an ID counter. The helper normalizes CRLF and CR to LF.
The companion checks user activation independently and trims only ASCII spaces and LF. Display exactly the
resulting 1–500 UTF-16 units, at most ten lines. Reject a leading slash, controls other than LF, format
characters other than ZWJ, line and paragraph separators, private use characters and unpaired surrogates.
The server rejects a question that would need trimming. See the [shared examples](../../tests/fixtures/a2ui_page_messages.json).

Confirm outside the page. Give Cancel focus. Escape and Back cancel. Keep Send disabled for the first 700 ms
of uninterrupted visibility. Return `cancelled` on cancellation and `busy` for the next ten seconds.
Allow only one question through to the answer at a time. A link prompt or pending New chat also blocks a question.
Queries and refreshes can continue. The other errors are `refused`, `unavailable` and `failed`.

On Send, POST the page surface, version, text and a new client ID to `/conversation/messages` as in the examples.
Retry a lost acceptance or 5xx with that ID for up to a minute, even if the owner hides the page. A 429 ends the
send with `busy`. Follow the returned ID at `/conversation/messages/{id}/page-answer` for up to ten minutes
including time in the background. Pause reads while hidden. Wait 300 ms after `running` and two seconds after
a lost read or 5xx. A stopped, interrupted or failed reply ends the wait with `failed`. Only a finished reply
returns Markdown, up to 12,000 characters. A cut or non-text content sets `more`. The page never receives those
other parts. Closing, hiding, reloading, stopping or replacing the frame drops its pending question or answer.

The chat records a [pressed step](#next-steps) with a reserved `next:page:` prefix on the client ID. Read
`pages=1` to get the stored `page` with `surface` and `title` on the user text part and show the title above
the bubble. Leave out Send again and automatic speech for this exchange. Manual speech remains available.

## Next steps

A finished reply can offer up to two things to say next, in its own language: "Set a monitor for new updates". With
`next=1` every message carries `next`, a list of up to two texts of at most 60 characters (let a button wrap); it is
empty for most replies, for one that asks a quick question and for one that did not finish. Draw each text as it is,
never as Markdown.

Show the steps as buttons under the newest reply only: its `status` is `done`, no message, result link or New chat
marker is newer, nothing is being sent, and the reply shows no open card that waits for a yes. Never show them in an
earlier conversation. Leave the draft alone, and ignore a tap in the first half second after they appear.

```json
{"next":{"message":12,"text":"Set a monitor for new updates"}}
```

POST this body to `/conversation/messages`, with no other parameter. It writes an ordinary user message with exactly
these words, whose `client_id` is `next:<reply id>` (reserved). A 202 returns the reply id, also when the same step is
sent again. A reply takes one press, whichever device it comes from: 409 `STEP_TAKEN` for its other step, and 409
`STEP_GONE` once the reply is not the last message of the current conversation, also when that conversation has ended by
itself after a pause. Both are final: remove the buttons and show the `message`. On `STEP_GONE` also put the words into
the message field, below a draft if there is one, and set the focus there: sent from there they are the owner's own
message. Keep the buttons on 429, 5xx or a lost response.

A pressed step has fewer rights than a message the owner writes: those of background work, plus what belongs to the
reply itself (a chart, a quick question, media, an attached file, a card from plain data). It approves nothing. Tools
that send, buy, delete or use a connected service are refused, and so are Python, scripts, Claude Code jobs and
changes to identity, censors and skills. bash only reads, files go into one folder, and a task, schedule or check it
starts may only work inside Nous. Nous then prepares what it can and tells the owner which part needs a message in
their own words.

A client that does not ask gets the reply without the steps, and so does Telegram.
[Examples](../../tests/fixtures/chat/next-steps.json) are shared by clients.

## Pictures and videos from the web

Request `media=1` on each read for `web_media` parts with `kind` (`picture` or `video`), `title`, `site` and `url`.
Without the flag, and on Telegram, the title and address are text. The server validates the HTTPS address
without DNS. It rejects private IP literals, single-label names, localhost and names under `.localhost`, `.local`,
`.lan`, `.home.arpa` and `.internal`. Downloading a preview is a separate step.

**Clients contact only Nous for previews.** Use `GET /companion/previews/{key}` on the installation's own
origin. A successful read gives a private JPEG. An absent or refused preview gives 404. If a read fails, including
on an older server, fall back to a compact button. Never retry against a third party automatically. Only a press
on that item authorizes the client to contact the player or original site. Ask again on reload.

- For a YouTube or Vimeo video in chat or on a card, derive the key from the same address you accept for the
  player, even on old messages. Use `youtube-` plus exactly 11 ASCII letters, digits, underscores or hyphens,
  or `vimeo-` plus 1–12 ASCII digits. Never send the full address or title in this request. Use the same proof
  as for card reads. Reserve a 16:9 button and load its picture near the viewport. On a cache miss Nous asks
  YouTube's image host, or asks Vimeo for the thumbnail address and reads it only from `i.vimeocdn.com`.
  For YouTube, Nous tries the maximum resolution, SD and medium thumbnails in order. It crops only
  the SD image to the middle 16:9 before saving. Clients use the returned picture as is.
  A press opens the usual fixed embed. Keep “Play video from YouTube” or “Play video from Vimeo” followed by
  the title as the accessible name. Direct MP4 and WebM files still wait behind a button naming the host.
- A chat picture can include `"preview": {"key": "picture-<32 lowercase hex digits>", "width": 640, "height": 480}`.
  Both dimensions are positive integers in pixels, at most 1568. When the tool runs in the app, Nous can fetch
  the original once under that turn's `web_fetch` permissions. Telegram turns send links without a picture fetch.
  If refused or unsuccessful the field is absent.
  Use chat proof to read this key. A read never contacts the original site. Show the JPEG at its own aspect
  ratio, within the reply width and 340 px high on web. Open the same JPEG in the viewer on a press.
  Keep a separate link to the original. Missing or invalid metadata keeps the “Show picture from” button.
  Web pictures on cards still require a press and have no preview.
- The [shared examples](../../tests/fixtures/chat/web-media.json) give the actual player hosts and destinations.
  Offer a link to the original on an unsupported video or a failed playback. Open external links in a new tab
  with `rel="noopener noreferrer"`.

Nous writes fresh JPEGs under `chat-files/previews` on the private volume. The daily sweep keeps pictures for
365 days and video previews for 30 days. Both share a 500 MB limit, oldest first.

### Single underscores in replies

Use the [shared inline examples](../../tests/fixtures/chat/emphasis.json) for the expected text, code, link,
emphasis and strong pieces. A single underscore opens emphasis after a word boundary and before a non-space.
It closes after a non-space and before a word boundary. Letters, decimal digits and underscores are word
characters. Leave doubled underscores, unclosed spans while streaming, and single words with internal
underscores literal. Preserve code and addresses, including link destinations.

## Charts

Send `charts=1` on every read to receive charts, including in older messages and replies made for Telegram. The web
client also requests tables, files, quick questions, web media, views and updates. Without exactly `charts=1`, a chart becomes a text part with its title
and a Markdown table. Only `tables=1` keeps that table. A client that sends neither option sees a list.

```json
{"type":"chart","chart":{"kind":"line","title":"Drying time","unit":"h",
 "labels":["2026-12-09","2026-12-10","2026-12-11"],"series":[{"name":"Hours","values":[6,null,7]}]}}
```

Each chart has a title of up to 80 characters. Treat labels and values as plain text. The renderer chooses the
scale, dimensions and colours. A chart stays at its position in the reply, even when the owner stops the reply.

- `line` and `bar` share `labels`, one `unit` (up to 12 characters, possibly empty) and `series`. Each series has a
  `name` and as many `values` as there are labels. Names and labels allow 24 characters. A finite number is a
  reading. A null is a gap. Show an isolated reading as a point. Display ISO dates as local calendar dates without
  shifting time zones.
- A line chart has 2 to 60 labels and 1 to 4 series. Bars use one series, 1 to 12 labels and a zero baseline.
  Express a share as a percentage. Larger datasets arrive as text tables with up to 60 rows and the omitted count.
- `figures` has 1 to 4 `items`, each with a `label` and a formatted string `value` (up to 16 characters). Optional
  fields are a `delta` string (up to 24 characters) and `tone` (`neutral`, `good`, `bad` or `warn`).
  On the web four figures form two equal rows of two or one row of four, in reading order.
- Offer a numeric table for each chart. Show it immediately if a plot cannot be drawn. The
  [shared cases](../../tests/fixtures/chat/charts.json) include the expected part or input error, text table,
  Telegram result, English screen reader sentence and rounded axis values in ascending order.

## Work on an open app card

For a card opened inside a reply, use the same [card stream and pending action
rules](../features/F092.2-agent-actions.md#live-card-steps) as in Cards. Its
`cardStep` events are separate from the reply's saved steps. Keep the bar
inside the card above the composer, and below any open dialog.

## Reply progress

The optional timeline sits beside `parts`. Continue to use `activity` when the timeline is absent. For example,

```json
{"seconds": 18.2, "items": [
  {"kind":"memory","label":"Looked in memory","detail":null,"state":"done","seconds":3.2,"count":1},
  {"kind":"search","label":"Searching the web","detail":"To check the opening times","state":"running","seconds":15,"count":1}
]}
```

- `seconds` measures elapsed work, excluding the queue. Each item also has its own elapsed seconds. Count on from
  the received values using a local monotonic clock while the reply and the relevant step are running. A change in
  progress wakes a read. The clock alone does not. Only the last item can be running.
- Show the server's `label` as text. The stable `kind` groups related tools. Adjacent successful calls of one kind
  share a line, a total duration and a `count`. A step of `kind` `service` names the connected service as the owner
  named it in Settings: “Using homeassistant”, “Used homeassistant, 3 times”. Calls to different services never share a
  line. A tool that no service has registered, and a reply saved before the names, say “a connected service”.
  The optional `detail` is the latest redacted reason, up to 120
  characters. A file path in it is cut to the file's name. Never infer a reason from a tool name or show an argument.
- Every item carries all six fields. A failed item can also carry `failure`: why it failed, as one finished sentence of
  the server, such as “It took too long.” Show it instead of “It did not work.” A failure of an unknown kind and older
  replies have none. It is never the text of the error.
  [Examples with every sentence](../../tests/fixtures/chat/step-failures.json) have the form of the ones below.
- A `state` of `running` becomes `done`, `failed` or `stopped`. A failed call stands
  alone. A restart stops the last saved running step. No step of a reply with `status` `done` is `stopped`. The server
  drops thinking under ten seconds when it ends. Writing is part of the total only. The list stops growing at 40 lines.
- A finished summary counts lines. Subtract the displayed whole seconds from the whole total for thinking and writing.
  A time below one second reads `under 1 sec`.
  [Example replies and display lines](../../tests/fixtures/chat/steps.json) are shared by clients.

### Progress in the chat and in Details

Use one steady line while a reply runs. Put the working sign first, then the running item’s label,
the total elapsed time and **Details**. Before the first item, use the activity word and omit Details.
Use the reply timestamp until the server supplies elapsed seconds. Between items, say “Nous is working”.
On a narrow line put the time below the label, both beside the sign, with Details at the right.
Keep the height steady as the words change. Truncate a long label with an ellipsis. Keep the full words in the panel. After 60 seconds in the
same running item, add “This step is taking long.” beside the label or on a second line if needed.
Announce a new step politely once. A clock tick or a late reason must stay silent.

When the reply ends, keep the still sign and a summary such as “4 steps, 1 min 44 sec.” If steps failed, say so
in the error colour on a line of its own below it, so that a long label leaves Copy and Details in place.
One failed step is named by its `label`: “1 step did not work: Searched the web.” Add no full stop to a label that
ends with one, or with ! ? or an ellipsis. Its `detail` says why Nous took the step, not why it failed. Several
are counted: “2 steps did not work.” Pressing the line opens Details with the first failed step in view.
Put Copy reply before Details. A reply without steps has no Details. The shared examples above supply
the data, final summaries and panel rows. Ignore the old live summary and earlier-items prompt.

- **Details** toggles one reply at a time. Choosing another reply replaces the contents. Expose expanded
  state and identify the controlled panel. Keep the chat width and scroll position. Use the same behavior
  in Earlier. Close on New chat, on a change of conversation and when leaving the chat.
- A panel beside the chat that shows the newest reply with steps goes on with the next reply once that
  one has its first step. A panel opened on an older reply stays there. A sheet stays on its reply.
  If the only step disappears, keep the panel on that reply. Show “The next step appears here.”
  while it runs and “Nous took no steps for this reply.” if it ends without any steps.
- On wide screens reserve space beside the chat. On the web the panel is 420px wide. When it cannot
  fit, show a modal sheet from the right, full width up to 720px. Move focus into it, keep the page
  behind it still and inert, and return focus to Details on Close, Escape or Back. Back dismisses the
  sheet before leaving the conversation. Earlier always uses the sheet to keep its reading width.
  If the chat was at its end on opening, show the new end on close. Leave a reader who had scrolled
  up in place. Use at least 44px web or 48dp Android touch targets.
- Keep **Close** beside **What Nous is doing**. Show the live picture first, then every step in order.
  Each row has its full label, a proportional duration bar and a time. Give the running item and each failed
  item its reason (`detail`).
  Append the step’s `failure`, or “It did not work.” without one, or “Stopped.” where applicable. Offer the saved pictures at their step.
  Follow new rows only while the reader is at the end of the list.
- On completion leave the panel open, change its heading to **What Nous did** and append **Thinking
  and writing** with the remaining time. The panel stays closed if the reader never opened it.
- With the panel closed, show one live picture below the line on narrow screens. On a wide screen it
  appears automatically beside the chat with its reason, **Hide** and **Details**. Hide lasts for this
  reply. An explicitly opened panel takes priority. Show the picture in only one place and keep access
  to the large viewer and Previous and Next.

### Pictures of what Nous sees

**Its browser.** With `views=1` a step of `kind` `browser` whose runs have pictures also carries
`"views": [{"run": "0123456789ab", "count": 8}]`, one entry a browser run, in order: joined steps can hold several. Every
step without pictures, and every step without `views=1`, has the six fields only. A new picture raises `count` and wakes a read.

`GET /conversation/views/{run}/{n}` is picture `n` of a run, from 1 to `count`: a JPEG, a browser's 1280 by 800, with the same
access as a message. While the step runs, load only the newest one. 404 for a run that no step of this chat names or a
number it does not have; 410 once the run is gone: its pictures are kept for 7 days, and only the newest 50 runs. An
answer may come from a cache for a day, so ask with `HEAD` and no cache whether they are still there.

Pictures are taken in replies to the app and the web page, not to Telegram: one after an action, at most one a second
and 40 a run, only while every page and frame in the tab is on the run's allowed addresses. A run can have none.

**A computer it uses** through an [external MCP server](agent-tools.md). A step of `kind` `computer` says
“Using the computer” or “Used the computer”, including for clients without `views=1`. Other connected services keep
the `service` kind. With `views=1` a computer step can carry
`"views": [{"run": "screen-0123456789ab", "count": 3, "source": "computer", "width": 1568, "height": 882}]`.
`width` and `height` are those of the entry's first picture, and are not there before it. `count` is 0 from the start of
the first call until the first picture is there, so keep a place for it; an ended reply has no entry with 0. Pictures
come after their step has ended too. Steps that follow each other share one entry, which moves to the newest of them; after any other
kind of step a new one starts. These pictures are at most 1568 pixels a side, in the shape of the screen, and are kept for
7 days whatever their number.

A server counts as a computer when the owner has turned on its images and allowed its tool named `Screenshot`, and the
reply may call that tool. A picture that a call's result brings is kept. After a call that brought none, Nous's server
asks that tool once by itself, beside the reply:

- only while no call to that server runs or waits, since a server can answer one call at a time; a call of Nous ends it;
- at most one every 2 seconds, 5 seconds long and 60 a reply. One that was skipped is made up for by the next;
- after one that failed it waits 30 seconds, and after a lost connection it asks no more in this reply. It opens no
  connection and ends none, and a failure is a line in the debug log;
- it is no call of Nous: the model, the tool-call record and the execution ledger never see it. With
  `NOUS_ACTION_GATING_ENABLED` on there are no pictures of a computer, because that check is for a call the model made.

The server's `Screenshot` must not disturb its last `Snapshot`, whose element numbers later calls use: Windows-MCP keeps
them from version 0.9.1 on; 0.9.0 and older lose them. When a call after such a picture fails because an element is not
known ("Failed to find element with label"), Nous's server asks for no more pictures in this reply.

| Pictures of | Kept in | For |
|---|---|---|
| Nous's browser | `<workspace>/browser-task/<run>/view-NNN.jpg`, with the run's other files | 7 days, the newest 50 runs |
| a computer | `/var/lib/nous/chat-files/screens/<run>/view-NNN.jpg`, on the private `nous-chat-files` volume | 7 days, by the daily message sweep |

When that volume is missing or cannot be written to, a reply goes on without pictures of a computer and leaves one
warning in the log.

## Reading

`GET /conversation/messages` with `before`, `after` (a message id), `limit` and `seen`. `limit` of 0 or below counts
as 1; above 100 counts as 100. An id or limit that is not a whole number, or beyond 64 bits, is 400 `BAD_REQUEST`.
Each answer includes `{"rev", "start", "reset", "more", "open_surfaces", "messages"}`. Without `after` the messages are the newest page (or those below
`before`), oldest first. With `after` they are the oldest messages above it, in rising order, up to `limit`; `more`
true means there are further ones.

Ids become visible in rising order: a client that has seen an id never misses a lower one that appears later, so the
highest id you hold is a safe place to read on from.

### Current conversation

Every page carries `start`, the first message ID of the newest session, even when the page contains older
messages. When New chat has no turn after it, `start` is the visible marker ID. A repeated New chat may
only record an invisible receipt and leaves that boundary alone. Before any conversation or marker, `start`
is zero. Result links never move it. The server still sends the same messages to older clients.

Match delivery receipts on each page, then discard held messages below `start`. Keep the marker as a
polling cursor and hide it from the reader. Show result links after the boundary. Stop loading backwards
as soon as the first held ID reaches `start`, even if `more` is true. Ignore an older request that crosses a
change of boundary. Keep the draft, pending messages and attachments separate from these received rows.

New chat shows the empty screen at once when the marker arrives. A reply in the old session keeps running.
An idle timeout alone leaves the last conversation visible until the first turn of the next session arrives
from any device, including Telegram. Never set a local timer to clear the screen.

Before discarding older rows, keep the ID, session and Telegram origin of each running reply. Include
these IDs when computing the lowest running ID for polling. Clear each reference when its own reply
ends. Show one notice above the field with Show linking to that session in Earlier. Offer Stop by reply
ID only for a reply started by the companion or a phone, even when Telegram started the new chat.
A fresh page can miss an older running reply outside its newest page. No extra lookup is needed.

The loop, while the chat is on the screen:

1. Fetch the newest page (50 messages), sending the supported display options. Keep its `rev` as `seen`. When `more`
   is true, older messages exist. If this read fails as in step 7, wait and do it again.
2. Next read: `seen`, and `after` = the highest `id` you hold (0 for an empty chat), or one below the lowest `id` of a
   message you hold as `running`, whichever is lower. Put each message in its place by `id`, replacing one you hold.
3. When nothing has changed since `seen`, that read waits up to 20 seconds for a change and then answers with the same
   `rev`. While a reply is being written, the server holds each answer for 0.3 seconds, up to 2 for a very long
   reply, so a client needs no pause of its own. Set the client's read timeout above 25 seconds.
4. `more` true on a read with `after`: read the further pages at once, with `after` = the highest `id` of the last
   answer and without `seen`; a read without `seen` never waits. When the last page is in, the `rev` of the first page
   becomes `seen`: what changed meanwhile is then read at once. If a page fails, keep the old `seen` and go to step 2.
5. `reset` true: drop what you hold and use this answer, the newest page, as a first read (`more` then means older
   messages). The server does not send it for a restart, but may send it at any time for another reason.
6. Look at the status before the body. 404 `CHAT_OFF`: stop and show that the chat is off. 403 with the code
   `DEVICE_CHAT_NOT_ALLOWED`: stop and say that this phone may not use the chat. 403 with `DEVICE_TOKEN_REJECTED`: stop,
   delete the token, say that the phone is no longer paired. Any other 401 or 403, a redirect, or a 2xx that is not JSON
   (a login page in between): stop and say that the owner has to sign in again. The owner can take the permission back
   while a read waits: that read then ends at once with the 403, and carries no messages.
7. Connection lost, a timeout, a server restart, or any 5xx (also 503 `PROOF_NOT_CHECKED`), whatever its body: wait a
   moment (a second or two, growing) and read again with the same `seen`. After a restart no message stays `running`: a
   reply that was cut off reads as `interrupted`.
8. Stop the loop and end its read when the chat is not on the screen. When it is again, go on at step 2 (at step 1 if
   you have no `seen`).

```
take(page): if page.reset: held = {}
            held = merge(held, page)
            held = keep rows with id >= page.start

held = {}; seen = none                                                # both are kept while the chat is off the screen
while on_screen:
    try:
        if seen is none: page = GET(); take(page); seen = page.rev; continue
        after = min(max(held.ids, default 0), min(running.ids) - 1)   # no min when nothing runs
        page = GET(after=after, seen=seen); rev = page.rev; take(page)
        while page.more and not page.reset:
            page = GET(after=highest id of page); take(page)
        seen = rev
    except (connection error, timeout, 5xx): sleep(backoff)           # seen stays as it was
    except (404 CHAT_OFF, 401, 403, a redirect, 2xx not JSON): break
```

Older messages: `GET` with `before` = the lowest `id` you hold; `more` true means that still older ones exist. If such
a page brings a message that is `running`, end the read under way and leave `seen` out until a read succeeds (`after` as
in step 2). If a `reset` emptied your list after you asked for the page, throw the page away.

### Earlier conversations

On the web, use the same quiet selection colour for the current date filter and conversation as for
the selected place in the top bar. Keep the filter's outline and the row's current-page indication.

These reads use the same authentication, chat permission and switch as the live chat. Use the device's
IANA time zone for `tz`, for example `America/New_York`, and group rows by the local date of `at`. Keep
date strings as calendar days. A day runs from local midnight to the next local midnight, including when
the clocks change. A conversation that crosses midnight belongs to its first day.

- `GET /conversation/earlier?tz=America%2FNew_York` returns `{"conversations": [...], "more": false}`.
  Each item has `session` (string), `first` (first message ID), `at` (timestamp with offset), `messages`
  (count of owner and assistant messages), `title` and `telegram` (whether the first message came from
  Telegram). The title comes from the episode, the first owner's words on one line up to 80 characters,
  or “Conversation”. The current session is excluded. After New chat the previous session is immediately
  available here. Items are newest first. While `more` is true append a page with `before` equal to the
  last item's `first`. The default `limit` is 30, clamped to 1 through 100. Optional `from` and `to` are
  inclusive YYYY-MM-DD dates. A single day uses the same date for both. Last 7 days includes today.
- `GET /conversation/days?tz=America%2FNew_York&month=2026-03` returns a count by local date, for example
  `{"days":{"2026-03-08":2}}`. Only dates with earlier conversations appear. Enable those dates in the
  month picker and allow a single date or both endpoints. Invalid dates, month, time zone, reversed
  ranges and invalid numeric parameters return 400 `BAD_REQUEST`.
- `GET /conversation/messages?session=<id>` reads a snapshot of that session. Send the usual part options
  (`tables=1&charts=1&files=1&views=1&updates=1&cards=1&media=1&next=1&pages=1`) and use `before` and `limit` as above
  for messages. Unknown sessions give an empty page. This read never waits, even with `after` and `seen`.
  Keep it separate from the live loop. Its `start` still describes the current chat, so do not trim this
  snapshot using it or change the live cursor, unread count or pending messages.

Place Earlier next to New chat. Show the list and reader side by side on wide screens and one at a time
on phones. Back returns through the list to the previous place in chat. Render message content, steps and
Copy with no composer or Stop action. For an open quick question show its title and “Not answered”.
For a live approval show its title and “Open in Cards” leading to the card. Reading sends no answer or
read receipt and cannot resume a session. Clear history with chat when permission ends.

### Search messages

Send `POST /conversation/search` with the same proof as a chat message. Put the query only in the JSON
body. Keep search terms and returned words out of addresses, logs, statistics and saved state.
[Examples for both clients](../../tests/fixtures/chat/search.json) include a scan capped at three rows
to demonstrate an empty page with a continuation.

```json
{"q":"map","limit":20}
```

```json
{
  "hits": [
    {"id":40,"session":"plans","at":"2026-11-02T13:00:00+00:00","role":"user",
     "current":true,"field":"text","left":"Find the ","match":"map","right":""}
  ],
  "before":null,
  "scanned_to":"2026-11-02T13:00:00+00:00"
}
```

Only `q` is required. Trim and collapse whitespace and normalize both sides to NFC before Unicode
case folding. The query must have 1–120 characters after normalization. Matching is literal and
accent-sensitive. Omit `before` initially. Pass a positive message ID to search strictly below it.
The default `limit` is 20, valid from 1 to 20. Invalid JSON or fields return 400 `BAD_REQUEST`.
Bodies over 4 KiB return 413 `TOO_LONG`. The usual chat refusals apply, including 503 `NOT_READ`.

Search covers retained user and assistant messages with a session, including the current one, in
states done, failed, interrupted and stopped. User text keeps its punctuation. For replies, keep
link and image labels, bare addresses, code inside fences and table cells. Remove fence lines, table
separators, leading headings, quotes and list markers, paired emphasis and strike marks and backticks.
Single stars and underscores remain. Search file and picture names and captions, reply video names and
captions and web media titles even after file expiry. Skip other fields, cards, charts, steps, updates
and suggested actions. Each hit is the first match in one field of one message, newest message ID first.

Show the local time and date, You or Nous, and the plain strings `left`, **`match`** and `right` together.
The excerpt keeps the original case and up to 60 characters of context on each side with an ellipsis
where clipped. For `field` values `name`, `caption` or `title`, prefix File, Caption or Title respectively.
Use no prefix for `text`. Label a `current` result and its read-only view “Current conversation”.

Each request examines up to 2,000 messages or about 2 MiB. A non-null `before` is the last examined
ID. Request the remaining count until 20 hits, exhaustion or four requests per press. Offer “Show older”
while a cursor remains. Name the submitted words in the status line, since the field may hold other words by
then: “3 messages found for "peas".”, or “3 messages found so far for "peas".” while a cursor remains. With no
hits yet use “Nothing found for "peas" back to 3 November.” using the local day of `scanned_to`, the last timestamp
examined (null for no rows). Only exhaustion means “No messages found for "peas".” Keep results on failure and
offer “Could not search for "peas".” with Try again.

Search replaces the dates until cleared. Emptying the field clears it too, typing other words does not. Open a result with the usual session snapshot, paging until the ID
is present or passed. Focus and mark that message until scrolling or leaving. If gone, show “This message
is no longer available.” Back restores the link, list position and cursor. Cancel obsolete requests and
discard search state on leaving Earlier, sign-out, loss of permission or chat switch-off.

## Updates

[Wire examples](../../tests/fixtures/chat/updates.json) cover the list, detail, result link, question, read
requests and alert. Use the chat proof on every request. The same device permission, switch and refusal rules
apply. Keep this content private and clear it with the chat when permission ends. The cards stream carries
neither the count nor the reports.

- `GET /updates?limit=30&before=19` returns `updates` in descending id order, `more` and the agent's total
  `unread` count. Omit `before` for the newest page. Use the last id as the exclusive cursor for older rows.
  The limit defaults to 30 and is clamped to 1 through 100. Each row has a positive integer `id`, a `kind`
  of `report`, `warning` or `result`, plain `source`, `title` and `preview` (up to 200 characters), and
  offset timestamps `created_at` and `read_at`. A null `read_at` means unread.
- Rows include `group` and `needs_look`. A Check belongs to `checks`, a Goal to `goals` and all other sources
  to `tasks`. Warnings have `needs_look: true`. On older servers, show rows without a group only under All
  and use `kind == "warning"` when `needs_look` is absent.
- Pass `group=checks`, `group=tasks` or `group=goals` to filter before paging. Omit the parameter for All.
  Other values return 400 `BAD_REQUEST`. The cursor and `more` apply to that group. The unread count
  always includes every group.
- `GET /updates/{id}` returns the same fields plus the complete `body` string and ordered `parts`.
  Render the text, tables, code and charts with the reply renderer. Treat every string as data, never HTML.
  A fenced block labelled `chart` containing valid chart JSON uses the same validation and table fallback
  as a chat chart. Unrecognised blocks remain text. The web link is `/companion#/updates/<id>`.
  Unknown, expired and other agents' ids return 404. A read here alone leaves read state unchanged.
- On opening the report, `POST /updates/read` with `{"ids":[18]}` (1 to 100 positive ids). For Mark all
  as read use `{"up_to":18}` with the newest id shown, so a newer delivery stays unread. Use one form only.
  Both return `{"unread":0}` with the remaining count. Missing and foreign rows are ignored. Repeats
  preserve the first read time. Read state is shared by all the owner's devices.
- The same notice of one check makes one row a day. Two checks whose names read alike have a row each.

### Files from background work

When a task, a check or a goal sends a file to Telegram with `send_file`, Nous keeps a copy in the chat file
store. Add `files=1` to `GET /updates/{id}` to get the file parts after the text, in the same form as in the
[chat](#files). Fetch them from `/conversation/files/{id}` with the chat proof and show them with the same views.
Without the option each file is a line of text such as `Picture: beds.png`, so older apps need no change.
`files` in the wire examples holds both forms.

- The files of a background task, a scheduled task or a workflow stand under its result. Until then only
  Telegram shows them.
- A run that writes no result of its own gets one row, also for several files. This covers goals, checks inside
  a workflow, tasks without a notification and tasks whose result goes back to Nous. The title is the first
  file name (`plan.pdf and 2 more`) and the kind is `report`. Another file of the same run marks the row unread
  again. The phone gets no alert, because Telegram has announced the file.
- A task or workflow that ends without the result it should have written gets one row as well, about an hour after
  its end. The title says what was running and the body names the files. The phone gets no alert.
- Nous keeps a copy only when the work certainly comes from the owner: its first cause is a goal or a session of
  the owner's chat. This needs `NOUS_INTENTIONS_ENABLED`.
- A schedule from before the shared chat counts too when its first cause names the configured private Telegram
  chat (`origin_channel` is `telegram:<NOUS_TELEGRAM_CHAT_ID>`) and the file went to that same chat, so the copy
  shows only what the owner has there already. A group never counts. Files of a schedule without such a cause, of
  a check that was not made inside such work, and of tasks and workflows from before the shared chat go only to
  Telegram.
- The copy is made after Telegram has accepted the file. A failed copy changes nothing about the send, and the
  log gets the error class only.

The copies of a run hang on one hidden row of `heart.chat_messages` (role `result`, origin `background`, status
`deleted`, `client_key` `files:<run>`, for a workflow one per retry). The chat, its history and the model never read it.

### Reading updates on the web

The web companion keeps the selected group for the life of the page. All shows every update.
Needs a look collects unread items marked for attention and those marked for attention from today,
including read ones. Other items appear once under their local day. Opening an update preserves the
position of its row. While the reader is open on a wide screen, refresh the visible list on each revision.
Keep existing rows in their groups, classify arrivals on receipt and keep the selected row in the list
even when it moves past a page boundary. Mark that row with `aria-current="true"`. On returning to
the list, use the latest read state for grouping.

From 900 px wide the reader opens beside the list. On smaller screens, Back to updates returns to the
list. A link can open an update outside the chosen group. The live chat continues in the background.
Show Mark all as read only under All, since it covers every group. Use the newest listed id for
`up_to`. Announce success in a status message and return focus to the Updates heading. If the list
fails to load, explain how to retry before marking all as read.

### Updates in the conversation

Add `updates=1` to **every** read of `/conversation/messages`. This includes `unread` and `updates_rev`
in the page. Refresh an open list when that opaque revision changes. Continue long reads using the ordinary
`rev` for `seen`. No separate timer is needed. Without this option, result links and about labels are
omitted. Older servers may omit the new fields.

A task started from the owner's chat can append one `result` with status `done` and null session,
reply, activity, steps and client id. Its one text part says `Finished: Garden plan` or
`Did not finish: Garden plan` and carries the numeric `update` to open. Keep showing any running
assistant reply as running. This link starts no turn. The `result:` and `files:` client id prefixes are reserved.

For Ask about this, show the selected title above the field with a Remove action. Send the id in
`update` with the owner's question and preserve it on retry. The model gets one labelled background
data block with up to 8,000 body characters and a truncation notice if needed. The thread keeps an
`about` part (text and update id) followed by the owner's words or attachments. Files alone use the
usual attachment prompt. The server also supplies the report to the next three owner messages in this
session, including Telegram. Only the original choice shows the label. A new choice replaces it, and
a new session clears it. Send the id only when choosing a report. An unavailable or foreign id, an
invalid id, a message with neither text nor files or `/new` with an update returns 400 `BAD_REQUEST`.

### Mobile delivery

The FCM data object contains exactly three strings, for example
`{"type":"update","id":"18","kind":"result"}`. Handle this type before the existing version check
for cards. Only actively paired installations allowed to chat receive it. Fetch the detail with chat
proof on opening. Keep reports silent. Use an audible alert for warnings and results. The server holds
report alerts through quiet hours and checks unread status before delivery and retry. A restart during
quiet hours resumes unread report alerts from that window. If the server stays down past the end of
quiet hours, the reports remain unread in the list and no catch-up alert is sent.
FCM can hold update alerts for up to 24 hours. The phone checks the update by id and suppresses
the alert if it knows the update has been read. Offline, it may still show a generic alert.

Migration 165 creates `heart.owner_updates`. The server records updates only while chat is on and
sweeps them after 365 days. Reading an update has no effect on the model's result inbox. The live
setting **Send updates to Telegram too** defaults on. Turning it off suppresses saved reports and results
while chat is on. Until the app handles alerts, warnings still go to Telegram. Questions and approvals
stay in Cards and Telegram.

## Sending

`POST /conversation/messages` with `{"text"?: string, "files"?: [id, ...], "client_id"?: string, "update"?: id}`.
Send up to five different upload ids, respecting any lower configured limit. Text files together may occupy
up to 2 MiB. A file must belong to this agent, be less than a day old and still be waiting. A 400 for a bad
list or unavailable file consumes none of them. A successful send claims all files together. Preserve the ids
and their order on retry. Omit `files` or send `[]` for text alone. Without text, at least one file is required.
Only the model sees `NOUS_ATTACHMENTS_DEFAULT_PROMPT` in that case. Send `/new` separately.

`client_id` is a string of 1 to 64
characters, without a NUL or half of a surrogate pair, that the client makes up for each message (a UUID is fine), never
used before on any device. Store it with the message before the first try. A repeated send with the same `client_id` is
the same message and gets the same answer, for as long as the message is kept. It never runs a reply again, however that
one ended: to ask again, send the text with a new `client_id`.

Send one message or New chat at a time: wait until the one before is accepted or given up, not for its reply.
Otherwise two messages can change places, or one sent again lands in the new chat. Stop need not wait for anything.

- 202 `{"id"}`: the id of the reply being made, which is also the one to stop. It runs on the server whether or not the
  page stays open. By then the list has your message (with its `client_id`) and the reply (`reply_to` = that message).
  Do not count this id among the messages you hold: your message has a lower one, and a read with `after` = this id
  would skip it.
- 202 `{"new": true}`: the text was `/new` (never in the list); a new chat starts, as with `POST /conversation/new`.
- No answer (lost connection, timeout), 429 or any 5xx: send again after a few seconds, with the same `client_id`.
  Nothing is sent twice. After a 503 `PROOF_NOT_CHECKED` a new message can be in the chat already, with an
  `interrupted` reply; replies that were running before go on.
- 404 `CHAT_OFF`, 401, 403, a redirect, or a 2xx that is not JSON: as in step 6 of Reading. Keep the message and send it
  later with the same `client_id`: one refused while it was on its way can be in the chat already.
- Any other 4xx but a 404 or 405 without `CHAT_OFF` (no answer, see above) is final: do not send again; its
  `message` can be shown to the owner.

## Stop and new chat

- `POST /conversation/messages/{id}/stop`: 200 `{"ok": true}`, also for a reply that is finished or unknown. 409
  `TELEGRAM_REPLY` for a reply being written for Telegram, which the app cannot stop: do not offer Stop for a reply
  whose `origin` is `telegram`.
- `POST /conversation/new` with `{"client_id"?: string}`: 202 `{"ok": true}`. It counts at once: a reply that is running
  or waiting still finishes, and the next message starts a new session without waiting for it. The list then has a `new`
  marker with this `client_id`, unless the chat was empty or already ended with a marker (then the 202 is all). No
  answer or 5xx: send it again with the same `client_id`; it counts once. Repeat it by yourself for a minute at most:
  if none of them had arrived, a later one would begin a new chat in the middle of what went on in Telegram.

## Alert for a finished reply

When a reply asked for by a paired phone has ended and is saved, the server sends that phone one FCM data message,
for example `{"type":"reply","id":"42","status":"done"}`. The three values are strings: `id` is the id of the reply and
`status` is `done` or `failed`. It has no `v`, so apps that do not know the type ignore it. It has high priority, is
sent at once, also in quiet hours, and FCM holds it for up to an hour.

- No other phone gets it. The phone must still be paired, allowed to chat and have notifications on, and the chat must
  be on. A reply asked for on the web or in Telegram, a `result` link, and a reply that ends as `stopped` or
  `interrupted` send none.
- None is sent when a card for a decision (priority 2) made in the same reply has sent its own alert, or when the owner
  has written again or started a new chat after the question, also while the reply was still being made. This is
  checked again before the one second try, whose data is the same as the first.
- The message carries no words. Read the reply with `GET /conversation/messages?after=<id - 1>&limit=1` (without
  `seen`, so that it answers at once), with the same options and proof as any other read.
- Whether the app is in front, and what the alert says, is decided on the phone. The reply never waits for the alert,
  and a failed alert only leaves a line in the log.

## Errors

| Status | Code | Meaning |
|---|---|---|
| 400 | `BAD_REQUEST` | No text or only blanks, a `client_id` that is not 1 to 64 characters, has one that cannot be stored or was already used for the other kind (message or new chat), or `before`, `after`, `limit` not a whole number (or beyond 64 bits). |
| 403 | `OWNER_PROOF_REQUIRED` | No valid secret and no device token, or a device token while `NOUS_A2UI_ENABLED` is off. |
| 403 | `DEVICE_TOKEN_REJECTED` | The device token is held by no live device (revoked, unpaired, or not a token). Forget the pairing. |
| 403 | `DEVICE_CHAT_NOT_ALLOWED` | A paired phone the owner has not allowed to use the chat, or no longer allows. Keep the pairing; show that this phone may not use the chat. Sent before the switch is looked at, so also while the chat is off. |
| 404 | `CHAT_OFF` | The chat is switched off. |
| 409 | `STEP_GONE`, `STEP_TAKEN` | A next step that is no longer offered, or whose reply already took the other one. |
| 409 | `TELEGRAM_REPLY` | Stop: the reply is being written for Telegram. |
| 413 | `TOO_LONG` | The text is over 32,000 characters (Unicode code points). |
| 415 | none (`{"error": "Content-Type must be application/json"}`) | A call with only the proxy's secret that is not `application/json`. |
| 422 | `TELEGRAM_ONLY` | A command only the Telegram bot runs (`/start`, `/debug`, `/identity`, `/goal`, ...). |
| 429 | `BUSY` | Four replies with `origin` `companion` or `phone` (the web page and the phones share them) are already running or waiting (Telegram's do not count). Send again every few seconds until it is accepted, with the same `client_id`. |
| 503 | `PROOF_NOT_CHECKED` | A phone's token could not be looked up. Try again after a moment, as for any 5xx. |
| 503 | `NOT_READ` | Reading: the messages could not be read. Read again after a moment. |
| 503 | `NOT_SAVED` | The message or the new chat could not be saved. Send again with the same `client_id`: an earlier try may have gone through. |
