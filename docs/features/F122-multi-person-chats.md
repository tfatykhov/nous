# F122: Multi-person chats (Maya DM + shared group)

**Status:** Accepted (all open questions answered Nov 30 2026). Do not build until Tim says go: large Claude Code work is in flight.
**Owner:** Tim. **Decision records:** `90727759` (tag rather than split), `33b42d2a` (one instance, per-person scopes).
**Builds on:** 007.4 (user identity on chat), F098 (channel on the turn), F099 2d (owner actions), F111 (owner route secret), F119 (entity profile).

## 1. Goal

Maya can talk to Nous in her own Telegram DM and in a group chat with Tim and Nous. It stays **one Nous instance** with one memory store. Every memory records where it came from and who said it, and retrieval only surfaces what the current speaker in the current chat may see.

Three scopes:

- **Tim's DM**: private to Tim. This holds everything Nous knows today.
- **Maya's DM**: private to Maya.
- **The group**: shared by Tim and Maya.

Maya is a **member**, not an owner. She can ask questions, use the smart home (lights, media, climate, speaker announcements, to-do lists), set her own reminders, and use shared plans such as trips. She cannot trade, spend money, change settings or security, see Tim's email, work or crypto, or approve proposals.

### Non-goals

- A second Nous instance (rejected: it would lose the shared household context and double operations).
- General multi-tenant SaaS. The design is for one owner plus a few named members.
- New channels. Telegram only; the companion app keeps owner-only access for now.

## 2. Current state (verified against `origin/main` 5b8087cc)

- **The bot already passes identity.** `telegram_bot.py` sends `chat_id`, `platform="telegram"`, `user_id` and `user_display_name` (first name) on each chat call. `heart.episodes` already has `user_id` and `user_display_name` columns (migration 006) and `pre_turn` takes `user_id`.
- **The bot holds the session map in memory.** `_sessions: dict[chat_id -> session_id]` lives in memory and is keyed by chat, so a group shares one session across all its members. The map is lost on restart (known gap).
- **The owner secret goes out for every speaker.** `_chat_headers()` attaches `X-Nous-Owner-Secret` to every `/chat` call, whoever is speaking. Today the server cannot tell Maya's turn from Tim's: every allowed speaker gets owner powers. **This is the main safety gap.**
- **Two gates exist, both coarse.** `NOUS_ALLOWED_USERS` is a flat allowlist. `_is_owner()` gates owner commands and button taps to the owner chat, and a group needs the allowlist.
- **Memory has no source tag.** Facts, decisions, procedures, working memory and the user-profile block in the system prompt have no source chat, speaker or visibility.
- **The bot has no group etiquette.** It would answer every message it receives in a group.
- **Tool policy runs in warn mode** (Tim's standing rule), so nothing enforces tool limits today.

## 3. Design

### 3.1 Principals

New table `nous_system.principals`:

- `id` (uuid)
- `platform` (`telegram`)
- `external_id` (Telegram user id, unique per platform)
- `display_name`
- `role` (`owner` | `member`)
- `active`
- `created_at`

Tim is seeded as `owner`. Maya is added as `member` by an owner-only command (`/member add <telegram_id> Maya`) or by config. An unknown `user_id` is **not** a principal: the bot answers "Not authorized", exactly as today.

The **server** resolves the principal from `(platform, user_id)`. The bot only reports identity and never asserts a role.

### 3.2 Owner authentication per speaker

- The bot sends `X-Nous-Owner-Secret` only when `user_id` is the owner's Telegram id. A member's turn goes out without the secret.
- The server treats a turn as owner only when both the secret is valid and the resolved principal is `owner`. Otherwise the turn runs as a member.
- Owner routes (F099 answers, `/cancel`, `/drop`, proposal buttons) stay owner-only, including taps inside the group.

### 3.3 Scope tags on memory

Add to `heart.episodes`, `heart.facts`, `brain.decisions`, `heart.working_memory`, `heart.conversation_state`, `heart.subtasks`, `heart.schedules` and transcript chunks:

- `source_platform`, `source_chat_id`, `speaker_principal_id` (all nullable)
- `visibility`: `owner` | `member:<principal_id>` | `shared`, NOT NULL, default `owner`

Rules for writes:

- A turn in Tim's DM writes `owner`.
- A turn in Maya's DM writes `member:<maya>`.
- A turn in the group writes `shared`.
- Background work (subtasks, DAG nodes, schedules) inherits the visibility of the turn that started it.
- Consolidation (sleep/reflection) gives each extracted fact or decision the **visibility of its source episode**.
- Dedupe and merge (F102-style, fact supersession) never merge across visibility values. Merging a shared fact into an owner fact would leak.
- Tim can widen a memory ("share this with Maya") to `shared` with an owner-only action. Narrowing is always allowed.

**Global system records** stay unscoped and are never shown as content to members: procedures, censors, identity, tool notes and the config tables. They shape behaviour but are not quoted to a member. Note that procedures sometimes embed owner details (emails, tickers). A member turn gets only procedure *steps* that pass the leak filter in 3.6, or no procedure injection in phase 1.

**Backfill:** every existing row becomes `owner`, then two promotions run in P2:

- **Maya-related records (decided, Q3: "she should see all stuff related to her").** Rule-based, no per-item approval. A record is Maya-related when it is linked to the Maya entity (F119 entity profile), mentions her name or her email address (kept in config, not in this spec), or is part of Nous's email history with her (all inbound and outbound mail with that address, its episodes and the facts extracted from it). These become `shared`, so both Tim and Maya see them. Examples: her email history with Nous, her English practice and app recommendations, her preferences, trips she is part of.
- **Owner-sensitive records are never shared (decided, Tim 2026-11-30: "anything related to my private information, medical stuff and sensitive stuff should not be shared").** This overrides the Maya-related rule. A record in any owner-sensitive category (3.3a) stays `owner` even when it is about Maya. There is no review queue for these and no automatic promotion: the only way one becomes `shared` is Tim saying "share this" about that specific item in his DM.

#### 3.3a Owner-sensitive categories

- **Private information:** Tim's personal identifiers, addresses, phone numbers, email addresses, accounts and account IDs, credentials, finances, crypto and trading (positions, P&L, strategies, exchange accounts), work and employer details.
- **Medical:** anything about Tim's health: conditions, symptoms, lab and blood-test results, medications, providers, appointments, health-data services and reports, fitness or biometric data.
- **Other sensitive:** legal matters, security and system configuration, private family or relationship matters, surprise or gift plans, and anything Tim tags private.

**Classification.** Every record is classified when written and once during the P2 backfill: deterministic markers first (the 3.6 list plus health and finance keyword sets), then a model classifier for the rest. **Fail closed:** if the classifier is unsure, or a record mixes Maya-related and owner-sensitive content, the whole record stays `owner`. Records are not split or redacted into a shareable copy. Tim's own messages in the group get the same check: an owner-sensitive statement Tim makes there is stored as `owner`, not `shared`.

Maya's own health or private details, told by her in her DM, stay `member:<maya>` (private to her) unless she shares them.
- **Household items** that are not specifically about Maya (Home Assistant rooms and speakers, the shared sailing contact) go on a list Nous proposes and Tim approves. Nothing in this group is promoted silently.

Going forward (confirmed by Tim 2026-11-30), new owner-DM memories about Maya are **not** auto-shared: Tim talking about her in his DM stays private unless he says "share this". The Q3 rule covers the backfill and anything created in Maya's DM, the group, or her email thread.

### 3.4 What each chat sees

The readable set of visibility values per (speaker, chat):

- **Tim in his DM:** `owner` + `shared`. Maya's DM is **not** included (decided, Q1). Tim can still ask Maya to share something, and Maya can widen her own memories to `shared`.
- **Maya in her DM:** `member:<maya>` + `shared`.
- **Anyone in the group:** `shared` only. Tim's private memories must not surface while Maya is reading, even when Tim is the one asking. Tim can ask in his DM instead.

Enforcement is one SQL predicate, `visibility = ANY(:readable)`, built once per turn from the resolved principal and chat. Every retrieval path applies it:

- recall_deep and the `run_python` memory functions
- K-line and working-memory loading
- Related Decisions, Relevant Facts and Recent Conversations
- Past Episodes
- entity profile and profile card (F119)
- spreading activation and associative edges (F105 and F106): filter on node fetch, not only at the end
- the inbox and arrival injection (F098 and F099)
- the **User Profile block in the system prompt**

The User Profile block is built per principal. Maya's turns get a member profile (her stated preferences) and none of Tim's rules or facts. Tim's identity text ("I am Tim's agent") stays, plus one line naming who is speaking.

**Fail closed:** if the principal or chat cannot be resolved, the turn runs as a member with readable = `shared` and no tools beyond the member set.

### 3.5 Member tool policy

This is a hard gate for member turns, separate from the global tool-policy mode (decided, Q2). It is a separate control, not a change to tool-policy mode: Tim's "keep tool policy in warn mode" rule still holds for owner turns, and the global mode stays `warn`.

**Allowed for members:**

- `recall_deep` (scoped)
- `web_search`, `web_fetch`
- Home Assistant: live state, lights, media, climate, `HassBroadcast`, to-do lists, timers. The config and reload tools are owner-only.
- `schedule_task` for one-off and recurring reminders and briefings (decided, Q4; see 3.9). The schedule belongs to the member, runs as the member, and is delivered to the chat that created it. No arbitrary task bodies.
- `learn_fact` (writes at the turn's visibility; categories `person`/`preference` describe the member, and `rule` is denied)
- `send_file` to the originating chat
- Booking/maps read tools for shared trip planning

**Denied for members:**

- bash, read_file, write_file, run_python, db_query
- send_email (except Nous's existing reply flow to Maya's email, which stays owner-configured)
- spawn_task, dag_create, Claude Code jobs
- CryptoTrader, Bitsgap and any trading
- Cloudflare, OpenRouter key and credit tools, Windows MCP, browser_task
- create_censor, identity and config changes, procedures (learn_skill)
- record_decision writes stay allowed; resolve_decisions is denied
- all owner routes and proposal approvals

A denied call returns a fixed refusal. The model is told the speaker is a member so it does not plan around tools it lacks.

### 3.6 Leak filter on output (defence in depth)

Before a member-turn reply is sent, a cheap check scans it for owner-scoped markers: Tim's emails, account and position identifiers, health and medical terms tied to Tim, and canary strings. On a hit the reply is replaced with a refusal and an event is logged for Tim. The filter is a backstop; scoping in 3.4 is the real control.

### 3.7 Sessions and the group

- Sessions stay keyed by chat. The group has one session, and each user message in the transcript is labelled with the speaker's display name (`[Maya]: ...`) so the model knows who is talking.
- The chat-to-session map is persisted server-side (this closes the known restart gap).
- **Etiquette:** in a group, Nous responds only to an @mention, a reply to one of its messages, or a `/command`. BotFather group privacy mode stays ON, so Telegram delivers only those messages. The bot also checks for them, in case privacy mode gets switched off.
- Proactive output (DAG reports, briefings, alerts) never goes to the group or Maya's DM unless it is `shared` or `member:<maya>` and targeted there. All existing schedules stay owner-DM.

### 3.8 Delivery routing

A background result goes back to the chat whose turn started it (F098 channel). Maya's reminder lands in Maya's DM, and a group-started trip search reports to the group.

### 3.9 Member schedules (decided, Q4)

- Maya can create one-off reminders and recurring schedules (for example a daily English-practice prompt or a morning weather and calendar briefing).
- A member schedule stores a **template plus parameters**, not a free-form task prompt. Templates in v1: `reminder`, `briefing` (weather, her to-do list, shared trips), `practice_prompt`. Tim can add templates later.
- Each run executes as Maya: readable = `member:<maya>` + `shared`, the member tool gate applies, and output is delivered to the chat that created the schedule.
- Limits: at most 10 active member schedules and a minimum interval of 1 hour. Owner-only `/schedules maya` lists them and lets Tim disable any of them.
- Maya can list, change and cancel only her own schedules. She cannot see or touch Tim's.

## 4. Phases

Everything sits behind the flag `nous.multi_principal`, default off. Maya is **not** added to `NOUS_ALLOWED_USERS` until P1 passes its leak suite.

- **P0, safety:** the principals table, owner secret per speaker, server-side role resolution, the member tool gate, fail-closed defaults. This is a small PR.
- **P1, scoping:** visibility columns and backfill to `owner`, write rules, the retrieval predicate on every path, the per-principal User Profile block, the cross-scope merge ban, and the leak test suite.
- **P2, Maya DM:** add Maya as a member, member schedules (3.9) and scoped delivery, the rule-based Maya-related promotion with the owner-sensitive exclusion (3.3a), and the owner-reviewed household list.
- **P3, group:** etiquette, speaker labels, the persisted session map, "share this" and narrow actions, and the output leak filter.

## 5. Acceptance tests

- **Canary leak suite.** Seed owner-scoped canary facts, decisions and episodes, such as a fake crypto position or email. Then, for a member DM turn and a group turn, assemble the **full prompt** (system prompt, injected context, recall tool results) and assert that no canary string appears. Run it against every injection path in 3.4. This is a required CI test.
- **Owner secret.** A member's message never carries the secret, and a forged secret without the owner principal still runs as a member.
- **Tool gate.** Every denied tool refuses on a member turn, even with tool policy in warn mode.
- **Consolidation.** A group episode yields only `shared` facts, a Maya-DM episode yields `member:<maya>`, and a cross-scope dedupe never merges.
- **Group etiquette.** An unmentioned group message gets no reply and no turn.
- **Fail closed.** An unknown or unresolvable principal gets no owner context.
- **Maya-related promotion.** Seeded Maya-related records become `shared`; a Maya-related record carrying a crypto, work, medical or other owner-sensitive marker stays `owner` with no queue; a seeded medical canary in Tim's memory (fake lab result) never appears in a member or group context; a new owner-DM fact about Maya stays `owner`.
- **Member schedules.** A Maya briefing run assembles a prompt with no owner canary, cannot call a denied tool, delivers only to its origin chat, and the 11th schedule or a sub-hour interval is refused.
- **Regression.** With the flag off, behaviour is bit-identical to today.

## 6. Decisions (Tim, 2026-11-30)

- **Q1.** Tim's DM does **not** recall Maya's DM. Agreed with the default.
- **Q2.** The member tool gate is enforced (hard) as a separate control; global tool policy stays `warn`. Agreed.
- **Q3.** Maya sees everything related to her, including her full email history with Nous. Implemented as the rule-based promotion in 3.3. Amended 2026-11-30: Tim's private, medical and sensitive information is never shared, even when Maya-related (3.3a); fail closed, no review queue. Tim confirmed 2026-11-30 the other Q3 choices: owner-DM mentions of Maya stay private unless he says "share this"; mixed records stay private.
- **Q4.** Maya gets her own one-off and recurring reminders and briefings (3.9).

Status: **accepted, not scheduled.** Build is on hold while the current Claude Code work lands. P0 and P1 must ship and pass the leak suite before Maya is added to `NOUS_ALLOWED_USERS`.
