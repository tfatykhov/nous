<p align="center">
  <img src="docs/nous-project-image.png" alt="Nous - Minds from Mindless Stuff" width="800">
</p>

<h1 align="center">Nous</h1>

<p align="center">
  <b>The AI agent that remembers, checks its own work, and gets better with use.</b><br>
  A cognitive architecture grounded in Marvin Minsky's <i>Society of Mind</i>.
</p>

<p align="center">
  <img alt="Version 1.7.0" src="https://img.shields.io/badge/version-1.7.0-7c3aed">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776ab">
  <img alt="PostgreSQL 17 + pgvector" src="https://img.shields.io/badge/PostgreSQL%2017-pgvector-336791">
  <img alt="License Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-2ea44f">
</p>

<p align="center">
  <a href="docs/quickstart.md"><b>Quickstart</b></a> ·
  <a href="#why-nous">Why Nous</a> ·
  <a href="#features">Features</a> ·
  <a href="#how-it-thinks">How it thinks</a> ·
  <a href="docs/features/INDEX.md">Feature index</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

> *"To explain the mind, we have to show how minds are built from mindless stuff."* — Marvin Minsky

Most agents are brilliant for one conversation and blank the next. Nous is built to live for months: one agent, one database, and a growing memory of what it saw, what it decided, what worked and what didn't. It works on its own schedule, carries long jobs in the background, and is held to account by records of what it actually did.

Give it a goal and it works toward it over days, alone or with a team it forms itself: a coordinator hands tasks to specialist members, a sandbox member writes and tests code in an isolated box and opens pull requests, and a member with a connected service deploys the result. You set the limits; Nous asks only when it must.

## Why Nous

| | Most agents and harnesses | Nous |
|---|---|---|
| **Lifetime** | One session, then the context resets | Always on, with months of history in one database |
| **Memory** | A chat log, a notes file or a vector store | Typed memories (episodes, facts, procedures, decisions, censors) linked in a knowledge graph and consolidated every night |
| **Decisions** | Made and forgotten | Recorded with confidence and reasons, reviewed against outcomes, calibrated over time |
| **"Done!"** | Taken on trust | Checked against a durable ledger of the tool calls that really ran |
| **Rules** | Prompt instructions it may ignore | Censors and guardrails that block the action in code |
| **Initiative** | Waits for your message | Heartbeat checks, schedules, background tasks and multi-step plans |
| **Long work** | One prompt, one run | Goals that run in sessions over days, under limits the owner sets, with a team when the work needs one |
| **Code** | Runs commands on your machine | Runs them in a separate sandbox with its own network rules, pushes to its own branches and merges only where you allow |
| **Getting better** | Only when you edit its prompt | Learns procedures from what worked; every new lesson must pass a gate first |
| **Grading** | Grades itself | Background work is scored by a separate, deterministic scorer |

Nous is not a wrapper around a chat window. It is the long-lived mind behind one.

## Features

<table>
<tr>
<td width="50%" valign="top">

### 🧠 Memory with structure
Episodes, facts, procedures, censors and working memory, each with its own lifecycle. Recall fuses full-text and vector search, then spreads through a knowledge graph. A nightly sleep cycle consolidates, links and prunes.

</td>
<td width="50%" valign="top">

### ⚖️ Decision intelligence
Every significant decision is recorded with its confidence, reasons and deliberation trace. Similar past decisions come back before the next choice; outcomes are reviewed and Brier scores track calibration.

</td>
</tr>
<tr>
<td valign="top">

### 📈 Learns from experience
Procedures (Minsky's K-lines) are learned from clusters of successful decisions, episode lessons and error recoveries. A lesson gate checks each one against its evidence and against what Nous already knows.

</td>
<td valign="top">

### 🧾 Honest execution
Side-effecting tool calls are recorded in a durable execution ledger. Risky actions are gated by tier, and after each turn the agent's claims are checked against what actually ran.

</td>
</tr>
<tr>
<td valign="top">

### 🫀 Works without being asked
A heartbeat runs scheduled checks (health, Drive, email, or any check described in plain words) and escalates what matters. Schedules, background subtasks and durable multi-node DAGs carry long work.

</td>
<td valign="top">

### 📏 Measured, not self-graded
Finished background subtasks get a deterministic score from a separate scorer job, built to run under its own database role so the agent can read its scores but not change them.

</td>
</tr>
<tr>
<td valign="top">

### 📱 Shows its work
A dashboard covers memory, the graph, decisions, calibration, retrieval, the ledger, the heartbeat and DAGs. A companion app (web and Android) lets the agent answer with live, interactive UI.

</td>
<td valign="top">

### 🔌 Meets you where you are
Streaming chat over REST, an MCP server for other agents and tools, and a streaming Telegram bot with attachments. Tools include web search, Python, a shell, files, documents and an optional browser.

</td>
</tr>
<tr>
<td valign="top">

### 🎯 Works toward goals
The owner sets a goal and what done means; Nous works on it in sessions of its own, daily or until it is done, within the tools, tokens and time the goal allows. What it waits on the owner for stands at the top of the goal's page.

</td>
<td valign="top">

### 👥 Works as a team
A goal's coordinator forms a team from built-in member types (researcher, builder, analyst, writer, data worker), gives each a task, lets tasks wait on each other, and checks the result before the goal finishes.

</td>
</tr>
<tr>
<td valign="top">

### 📦 Builds and delivers code
A separate sandbox runs a team's commands with its own users, network rules and snapshots. Members push to their goal's own branches, open pull requests, read the checks and merge where the owner allows, then deploy through a connected service.

</td>
<td valign="top">

### 🔗 Uses your services
Tools of external MCP servers the owner adds and allows, with stored keys and sign-in. Keys stay outside the sandbox: a relay adds them on the host, and each grant names the goal it is for.

</td>
</tr>
</table>

### Everything Nous can do

Capabilities that change behavior sit behind documented flags. Items marked *opt-in* ship switched off; see the [environment variable reference](docs/reference/environment-variables.md).

<details>
<summary><b>🧠 Memory: what gets kept</b></summary>

- **Episodes** — each conversation is summarized; its verbatim transcript can also be kept in chunks next to the summary *(opt-in)*.
- **Facts** — extracted from conversations, scored for admission, tagged as actionable or not, and superseded when newer facts contradict them. Date-anchored extraction for events is *opt-in*.
- **Corrections** — when you correct the agent, the correction becomes a stored principle.
- **Procedures and skills** — learned K-lines plus skills taught with `learn_skill` from a URL, a file or inline markdown, delivered in full when recalled.
- **Censors** — Explicit rules that guide, refuse or stop a matching request. Corrections are kept as facts only.
- **Documents and attachments** — `ingest_document` chunks and stores whole documents; images, PDFs and text files arrive through Telegram and REST.
- **Working memory** — the state of the current task, with a timed cleanup.
- **Safe extraction** — conversation text reaches the extractor fenced off as data, not as instructions.
- **Dense documents** *(opt-in)* — enumerative extraction into atomic keyed facts, exact-key retrieval and exemplar-based recall for classification-style questions.
- **When a fact was said** — every fact writer that knows it stores the time it was said, never invented.
- **Entity profiles** — the sleep cycle writes short, dated profiles of the people, places and projects the facts talk about, each line citing its facts. The owner reads and corrects them on the dashboard; their use in turns is a setting (`off`, `trace`, `on`).

</details>

<details>
<summary><b>🔍 Recall and context</b></summary>

- **Hybrid search** — full-text and vector results fused by Reciprocal Rank Fusion, with a relevance floor and a staleness penalty.
- **Graph-augmented recall** — spreading activation across facts, decisions, episodes and procedures, with contradictions surfaced at recall time.
- **Re-ranking** *(opt-in)* — MMR diversity and a cross-encoder in `recall_deep`, plus multi-query expansion.
- **Context engine** — frame-adaptive, token-budgeted context assembly with deduplication and an anti-hallucination prompt.
- **Long sessions** — tool output compressed at ingestion with the full text one `cache_retrieve` away, four-tier pruning of old tool results, and history compaction with a hallucination guard.
- **Prompt caching** — a three-tier system prompt and a stable tool set keep most of each request cached. Sandbox runs, whose commands can outlast five minutes, use a one-hour cache; cache writes count in every run's tokens and caps.
- **Tool loading** *(opt-in)* — a call can send a core set of tools in full and let the model load the rest when it needs them, with a watch-only mode that measures the saving first.
- **Frame continuity** *(opt-in)* — short replies keep the frame of the conversation they answer, and a new session's first turn sees the channel's last reply.

</details>

<details>
<summary><b>🕸️ Knowledge graph and sleep</b></summary>

- **Cross-type graph** — typed edges between facts, decisions, episodes and procedures, created at write time and densified later. Linking transcript chunks into the graph is *opt-in*.
- **Sleep cycle** — consolidates and links memories, backfills orphans, re-links episodes, resolves contradictions, recovers abandoned conversations and cleans up dead edges.
- **Consolidation audit** *(opt-in)* — a reviewable changelog of what each sleep cycle changed.

</details>

<details>
<summary><b>⚖️ Decisions, calibration and self-monitoring</b></summary>

- **Pre-action protocol** — recall similar decisions, check guardrails, record intent before acting.
- **Decision records** — confidence, category, stakes, several independent reasons and a live deliberation trace.
- **Outcome review** — `resolve_decisions` closes the loop; Brier scores and a calibration factor keep confidence honest.
- **Guardrails** — CEL rules that block risky decisions.
- **Critic** — a smart frame selector and diagnostic critics, plus a decision-quality rubric fed by outcome signals (letting the rubric evolve itself is *opt-in*).

</details>

<details>
<summary><b>📈 Learning and identity</b></summary>

- **K-line learning** — procedures from decision clusters, episode lessons and error recoveries, each passing a lesson gate that requires cited evidence and refuses a lesson an existing procedure already teaches.
- **Procedure lifecycle** — procedures track how well they work; weak or stale ones are reviewed and revised or retired.
- **Identity** — character, values and protocols stored in the database, with an initiation protocol. A user profile split into core facts and current intent is *opt-in*.

</details>

<details>
<summary><b>🧾 Execution integrity</b></summary>

- **Execution ledger** — a durable record of side-effecting tool calls. A background send refuses to run without its record; other calls go ahead with a logged warning if the ledger write fails. It can also keep each call's redacted command and output *(opt-in)*.
- **Action gating** — tools are classed by side effect, and write, external and irreversible actions pass tiered checks first.
- **Claim verification** — after each turn, what the agent says it did is checked against the ledger.
- **Censor middleware** — censors can run read-only checks before an action proceeds and unblock it when the check passes.
- **Guarded sends** — background sends are keyed, so a retry does not send a second copy, and `send_email` works only toward an allowlist.
- **Undo journal** — before-state snapshots of the files, schedules and checks the agent changes.
- **Approvals** *(opt-in)* — a plan step can wait for the owner's answer; a waiting plan is parked and resumes when the answer arrives.

</details>

<details>
<summary><b>🫀 Autonomy and orchestration</b></summary>

- **Heartbeat** — health, Google Drive, email *(opt-in)* and prompt-defined checks; findings are deduplicated, escalated and summed up in a daily digest. Self-tuning of check parameters from outcomes is *opt-in*.
- **Known false positives** — a rules file closes recurring false alarms at ingest, each rule with an expiry date ([format](docs/reference/heartbeat-known-false-positives.md)).
- **Fault detector** *(opt-in)* — flags faculties that fail silently: stalled sleep phases, collapsing change ratios, retrieval canaries.
- **Subtasks and schedules** — a background worker pool, cron and one-shot schedules, and inline subtasks.
- **DAG orchestration** — multi-node plans with at-least-once result delivery, node timeouts, a wall-clock reaper and token accounting. Stall detection and per-frame concurrency caps are *opt-in*.
- **Intentions and continuation** *(opt-in)* — every spawn records why it was started; when results arrive the agent follows up, and outward actions become proposals the owner approves.
- **Coding jobs** *(opt-in)* — from a shell held to an allowlist, the agent can launch Claude Code jobs in their own worktrees and follow their pull requests.

</details>

<details>
<summary><b>🎯 Goals</b></summary>

- **A goal** has a title, what done means, a plan and limits: sessions, tokens, time and the tools it may use. The owner sets goals or approves the ones Nous proposes. A goal can also be started from the owner's Telegram chat (`/goal` or a clear request).
- **Sessions** run on their own, paced so a goal does not crowd out the rest. A daily goal runs once a day and closes the day when its delivery is confirmed; a one-off goal runs until it is done.
- **Asking the owner** — approval requests and questions stand at the top of the goal's page with Approve, Reject and an answer field, and reach Telegram at once, in quiet hours too. Permissions are given when the goal is made, not asked for mid-run.
- **Standing access** *(owner's switch)* — the owner allows the sandbox, keyed services and background tools once, and new goals use them without asking again.
- **Any command on a goal** *(opt-in)* — the owner can allow a goal to run any command for a set number of hours.
- **Done means checked** — a done claim waits for open tasks and owner decisions, and a team's goal finishes on its own only when a separate check finds every success criterion met.

</details>

<details>
<summary><b>👥 Teams</b> <i>(owner's switches)</i></summary>

- **The coordinator** is a goal session's decision turn. It plans, gives tasks with `task_assign` (a title, a brief, what done means, tools, a model and input files) and follows them with `team_status`. It cannot send things out or start other work itself.
- **Member types** — built-in researcher, builder, analyst, writer and data worker, each with its own tools; the owner can edit them or add more, and later built-ins still arrive.
- **Tasks wait on tasks** — `after: [n]` lays out the work in one turn; each member starts when the tasks it needs are done, and their outputs are handed on.
- **What goes online is checked** — before a member that can reach the internet starts, its brief is checked for private details it does not need.
- **Limits per goal** — members, tasks, planning rounds and tokens per session and per task, set on the dashboard with no restart.
- **The Teams screen** shows what a team does now, its tasks, messages and members, and a replay of how the work went.

</details>

<details>
<summary><b>📦 Sandbox and code delivery</b> <i>(compose profile <code>box</code>, owner's switch)</i></summary>

- **The box** — two sandbox containers beside Nous run a team's shell commands as each goal's own user, with time, memory and process limits. A gate is their only network path and closes the server and, if the owner chooses, the home network. A keeper takes snapshots and restores a folder beside the live one. The image carries git, Python, Node, ripgrep, ffmpeg and tesseract.
- **Members' tools** — `box_run` runs a command, `box_keep` keeps a file in the task's folder, and sandbox members can read the team's files and keep notes.
- **Git through a relay** — the relay holds the code host's key, so the box never sees it. A member pushes to its goal's own `nous-box/<goal>/` branches, opens a pull request, reads its checks, fixes it on the same branch and squash-merges it when the host says it is clean. Merging works only in repositories on that goal's merge list, never in Nous's own repository, and within hourly limits.
- **Credentialed services** — the owner registers a service's key once; a sandbox command gets a local address and a one-run token, and the relay adds the real key on the host. Grants can name HTTP methods on one provider origin and can resume long provider jobs across runs.
- **Deploying** — a member with a connected service, such as Cloudflare's, puts the build member's files into its call by reference (`nous-artifact:<path>`, inside code too); up to 32 files, bound when its task starts.
- **Delivery evidence** — a box command counts as evidence of a test run, a commit or a push; a Telegram delivery (video included) is verified and recorded as a receipt.

Host setup, each step with its check and undo: [sandbox reference](docs/reference/sandbox.md).

</details>

<details>
<summary><b>🔗 Connected services</b> <i>(opt-in)</i></summary>

- **MCP client** — Nous uses the tools of external MCP servers the owner adds on the Integrations screen, with stored keys, sign-in, a call timeout and a switch for images.
- **Grants per goal** — a goal is allowed the services and tools it needs; outside content is marked as such wherever it lands.
- **Named file operations** — the owner can register a fixed call that sends one file and must return its checksum, so an upload is verified, not assumed.

</details>

<details>
<summary><b>📏 Measurement and evaluation</b></summary>

- **Task scores** — one deterministic score per finished background subtask from a separate scorer job (cancelled ones are recorded as not scored; DAG runs and intention chains get count-only roll-ups), with an autonomy scoreboard on the dashboard.
- **Retrieval eval harness** — per-source relevance labels, paired A/B configurations and a persistent eval database.
- **Retrieval telemetry** — recalls are logged with drop attribution: what was found, and where each candidate was lost.
- **Outside judge** *(shadow, opt-in)* — a separate model grades Nous's decisions and finished task reports, with an optional second judge; its verdicts are recorded, never acted on.
- **Work view** — every turn, tool call and model call is recorded with its numbers (and, where allowed, its redacted text), so the owner can follow what Nous did, call by call.

</details>

<details>
<summary><b>🛠️ Tools</b></summary>

- **Memory** — `record_decision`, `recall_deep` (by topic, or the latest conversations), `recall_recent`, `learn_fact`, `learn_skill`, `ingest_document`, `get_procedure`, `create_censor`, `cache_retrieve`, `db_query` (read-only, over the agent's own records).
- **Work** — `bash`, `read_file`, `write_file`, `run_python`, `send_file`, `send_email` (to an allowlist; the body can come from a file).
- **Web** — `web_search` (routed by query type across Tavily, Exa and Brave), `web_fetch`, and `browser_task` *(opt-in)*, an isolated agent loop on headless Chromium.
- **Delegation** — `spawn_task`, `spawn_sync`, `schedule_task`, `dag_create`, `dag_manage`, `list_tasks`, `cancel_task`, `heartbeat_check_create`, `heartbeat_check_manage`.
- **Goals and teams** — `goal_plan`, `goal_note`, `task_assign`, `team_status`, `read_goal_file`, and for sandbox members `box_run` and `box_keep`.
- **Companion** — `push_surface` and `propose_action`.

The [agent tools reference](docs/reference/agent-tools.md) lists every tool and which frames can use it.

</details>

<details>
<summary><b>📱 Interfaces</b></summary>

- **REST API** — chat (plain and streaming), memory, decisions, identity, heartbeat, DAGs and dashboard routes ([reference](docs/reference/rest-api.md)).
- **MCP server** — `nous_chat`, `nous_recall`, `nous_status`, `nous_teach`, `nous_decide`.
- **Telegram** — a streaming bot with attachments and file delivery; the owner can start a goal and answer its requests from the chat.
- **Dashboard** — a Svelte 5 app for memory, the graph, entity profiles, decisions and calibration, retrieval telemetry, consolidation, prompt-cache efficiency, the ledger, the heartbeat, DAGs, identity and autonomy, plus the Goals, Teams, Work and Integrations screens. Limits and tools sets every autonomy, team and sandbox setting live, with no restart; a change that loosens a protection asks first.
- **Companion app** — the agent answers with interactive UI: approval gates, findings cards and self-built micro-apps with charts, metric cards and tables that refresh live. It installs as a web app, and a native Android beta adds push notifications.

</details>

## How it thinks

Every turn runs through the Nous loop, and a sleep cycle feeds what was learned back into recall:

```mermaid
flowchart LR
    S([Sense]) --> F[Frame] --> R[Recall] --> D[Deliberate] --> A[Act] --> M[Monitor] --> L[Learn]
    L -.->|"sleep cycle: consolidate, link, prune"| R
```

- **Frame**: decide what kind of situation this is. The frame sets which memories, tools and models matter.
- **Recall**: rebuild the context this kind of work needs, within a token budget.
- **Deliberate**: check guardrails, recall similar past decisions, and record intent before acting.
- **Act**: call tools in a direct Anthropic API loop; side effects go into the execution ledger.
- **Monitor**: compare what was claimed with what actually ran.
- **Learn**: record outcomes, update calibration, extract facts and lessons.

## Architecture

```mermaid
graph TB
    IF["Interfaces<br/>REST · MCP · Telegram · Dashboard · Companion"]
    CL["Cognitive layer<br/>frames · context engine · pre/post-turn hooks"]
    BR["Brain<br/>decisions · calibration · guardrails · graph"]
    HE["Heart<br/>episodes · facts · procedures · censors · working memory"]
    BG["Background organs<br/>heartbeat · schedules · subtasks · DAGs · sleep"]
    GT["Goals and teams<br/>sessions · coordinator · members"]
    BX["Sandbox (compose profile box)<br/>boxes · gate · keeper · relay"]
    EXT["Connected services<br/>MCP servers · code host · providers"]
    BUS(("Event bus"))
    DB[("PostgreSQL 17 + pgvector")]
    IF --> CL
    CL <--> BR
    CL <--> HE
    BG --> CL
    GT --> CL
    GT --> BX
    BX -->|"keys added on the host"| EXT
    CL --> EXT
    CL --> BUS --> HE
    BR --- DB
    HE --- DB
```

- **One process, one database.** Brain and Heart are in-process Python modules sharing one connection pool: no network hop between the parts of the mind. Everything lives in one PostgreSQL database with pgvector, in four schemas: `brain`, `heart`, `nous_system` and `scoring`.
- **Multi-agent ready.** Every row is scoped by `agent_id`, so one database can host several agents.
- **A separate sandbox.** A team's commands never run in the application's container: they run in the box services, which hold no keys and reach the network only through their gate and relay.
- **Roles in the database.** The agent's own read tool, the application and the scorer log in as separate Postgres roles, so the agent reads only what it is granted and cannot change its scores.
- **Direct API.** Nous talks to the Anthropic API over httpx with its own tool-dispatch loop, and supports API keys and subscription tokens.
- **Async everywhere.** SQLAlchemy 2.0 with asyncpg, Starlette, pydantic v2.

## Built on the Society of Mind

| Minsky's idea | In Nous |
|---|---|
| **K-lines** | Procedures that rebuild the mental state a kind of work needs |
| **Censors** | Rules that block an action rather than rewrite it |
| **Frames** | One active interpretation per turn, switched explicitly |
| **Papert's principle** | Growth through better management of what is already known: detours, not replacements |
| **Parallel bundles** | Decisions backed by several independent reasons, not one chain |
| **B-brains** | A critic that watches the agent think (first phase shipped) |

## Quickstart

```bash
git clone https://github.com/tfatykhov/nous.git
cd nous
docker compose up -d
docker compose logs nous
```

On a fresh Compose database, open [Set up Nous](http://localhost:8000/dashboard/v2/). Enter the latest code from the startup log and save the owner password when shown. Add a server, test a model, save it as the default text model and finish setup. Use HTTPS or a trusted network. The [Quickstart](docs/quickstart.md) covers recovery, the database password and existing installations.

For automated setup, copy `.env.example` to `.env` before starting. For text jobs you can set `NOUS_MODEL_SERVER_URL` and `NOUS_MODEL_SERVER_MODEL` in `.env` with an optional `NOUS_MODEL_SERVER_KEY`. The [Quickstart](docs/quickstart.md) includes a home-server example without paid keys. Open **Settings → Models** through your login proxy to change assignments. Memory search can use a separate embedding server or OpenAI. Without either, it uses text only.

Chat and work with tools still need Claude. With `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` set, try a chat request.

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -H "X-Nous-Owner-Secret: $NOUS_OWNER_ROUTE_SECRET" \
  -d '{"message": "Hello, who are you?"}'
```

The secret header is required when `NOUS_OWNER_ENTRY_MODE=enforce` (see [environment variables](docs/reference/environment-variables.md)). From the Telegram bot's container, `python -m nous.ping SESSION_ID "MESSAGE"` posts one message with it.

The dashboard is at `http://localhost:8000/dashboard`. Opened directly, without the login proxy, it can read most screens; its edits, the Goals and Integrations screens, the Work screen's sessions and change details, and a model call's text require the proxy's secret, which the login proxy adds. Migrations run on startup. The [Quickstart guide](docs/quickstart.md) covers Telegram, local development and verification.

The sandbox for teams is optional: its services start only with `docker compose --profile box up -d` after the host steps in the [sandbox reference](docs/reference/sandbox.md), and the owner turns it on from the dashboard.

## Documentation

| | |
|---|---|
| [Quickstart](docs/quickstart.md) | Deploy from scratch, local development, verification |
| [Feature index](docs/features/INDEX.md) | Every feature and its status, including planned work |
| [What's shipped](docs/reference/shipped-features.md) | Ship notes, design rationale and invariants |
| [Environment variables](docs/reference/environment-variables.md) | Settings and feature flags |
| [REST API](docs/reference/rest-api.md) · [Agent tools](docs/reference/agent-tools.md) | The interfaces |
| [Sandbox](docs/reference/sandbox.md) | The box, its host steps, the relay, pull requests and credentialed services |
| [Database roles](docs/reference/database-roles.md) · [Repository rules](docs/reference/repository-rules.md) | Postgres roles of a deployment; the default-branch ruleset |
| [Project structure](docs/reference/project-structure.md) | A map of the code |
| [Research](docs/research/) | Design rationale, from the [Minsky mapping](docs/research/002-minsky-mapping.md) to [storage](docs/research/004-storage-architecture.md) |

## Relationship to Cognition Engines

Nous applies the decision-intelligence ideas proven by [Cognition Engines](https://github.com/tfatykhov/cognition-agent-decisions): decisions, deliberation traces, calibration, guardrails and bridge definitions. It is an independent implementation. Cognition Engines is a standalone server any agent can call; the Nous Brain is an embedded organ with no network overhead. **Same ideas, not same code.**

## License

[Apache 2.0](LICENSE)

## Acknowledgments

- **Marvin Minsky**, whose *Society of Mind* (1986) is the theoretical foundation
- **Cognition Engines**, which proved the decision-intelligence principles Nous applies
- Built with curiosity and too much coffee ☕
