# Nous Quickstart Guide

Deploy Nous from scratch. This guide covers Docker deployment (recommended), local development, all environment variables, and verification.

---

## Prerequisites

- **Docker** and **Docker Compose** (v2+)
- No provider credentials are needed to open browser setup. Choose an OpenAI-compatible server and a chat model with tool support, or sign in with your ChatGPT plan.
- **Embedding server or OpenAI API key** (optional, enables semantic search)

---

## 1. Docker Deployment (Recommended)

### 1.1 Clone and Configure

```bash
git clone <repo-url> nous
cd nous
```

#### Set up in the browser

On a new Compose database you can start without a model or an environment file. The Compose database still uses a public development password by default and publishes port 5432. Keep it off untrusted networks and set your own `DB_PASSWORD` before the first start for a permanent install. On plain HTTP someone on the network could read the code, password and keys. Use HTTPS or a trusted network.

```bash
docker compose up -d
docker compose logs nous
```

1. Open [Set up Nous](http://localhost:8000/dashboard/v2/) or substitute the server’s address. Enter the latest one-time code from the container log. The code changes on restart and after one hour. Until setup finishes, the dashboard reports **No model chosen yet** and work waits.
2. Save your owner password when it appears. Nous shows it once. The owner volume holds the credential key and the password and session digests. Back it up privately together with the database. A session has no time limit. Signing in ends the previous session. **Sign out** ends the current one.
3. Add the server and select or type a model. Choose **Save and test**, select the default model, then **Save models** and **Finish setup**. You can configure memory search now or later. Chat and enabled workers start when you finish setup. If the server refuses streaming, replies appear all at once.
4. If you lose your password, run the following command on the Docker host and save the new password. It ends every browser session. It requires the original owner volume. Losing that volume requires restoring its backup.

```bash
docker compose exec nous python -m nous.owner_login reset
```

If first setup stops after writing the owner files but before the database records the claim, Nous treats that installation as externally managed and closes enrollment. For a fresh installation with no data to keep, stop Compose, remove only that project's `pgdata` and `nous-owner` volumes, then start Compose again.

#### Use the Android app without Telegram

Give each person a fresh VM with its own Compose project, database, owner volume and workspace. Repeat browser setup there. Leave both Telegram tokens and the Telegram chat ID unset. Keep PostgreSQL private. For Tailscale HTTPS forwarding to the local port, add these settings to `.env` before startup. Supply your own database password before the first start. Connect the VM and phone to the same tailnet and restrict access to the intended devices. Keep both addresses private.

```dotenv
DB_PORT=127.0.0.1:5432
NOUS_PORT=127.0.0.1:8000
NOUS_COMPANION_CHAT_ENABLED=true
NOUS_COMPANION_PROOF_REQUIRED=true
```

Use the private dashboard through a trusted tunnel or a private HTTPS address. For later environment changes run `docker compose up -d nous`. If you manage chat in dashboard settings, check the saved chat switch there too. Stored settings take precedence. To omit the idle bot container from a new install run `docker compose up -d postgres nous nous-scorer`.

1. In **Integrations → Devices**, enter the exact Tailscale HTTPS origin in **Address for phones**, including any nonstandard port. It can differ from the dashboard address. Optionally enter the person label for the app and a separate device name. Choose **Show a code**. Scan the QR code or open the pairing link on the phone. Keep it private. Anyone with the unused code can pair for five minutes. Leaving the address blank gives a manual code only. The page never guesses the address from the dashboard or contacts an external QR service.
2. Press **Open in the Nous app** and confirm, or type the address and code. Back on Devices, enable **Chat with Nous** for that phone. Check the global **Chat in the companion app** setting if chat stays off. Revoke a lost phone here.
3. Send a message, attach a text file, start a new chat and search for the first message. Read aloud can use the device voice. Set a reminder and look in **Updates**. For notifications while the app is closed, mount the Firebase files read-only as shown in Compose, configure [push](reference/environment-variables.md) and allow Android notifications. All servers used by the same Android app need the same Firebase project. Keep a separate service credential on each VM. Without push, open the app to check Updates and cards.
4. For optional background questions and approvals, enable the result inbox, intentions, continuation and intention cards together (`NOUS_RESULT_INBOX_ENABLED`, `NOUS_INTENTIONS_ENABLED`, `NOUS_CONTINUATION_ENABLED`, `NOUS_INTENTION_CARDS_ENABLED`). Keep the companion enabled. Tap the card to answer. A question in an ordinary chat can also use a small inline form.

**Optional tool limit**

The Tools settings cover background permissions. To limit interactive chat as well, set a server-wide list and recreate Nous. The example keeps chat presentation, memory, web, reminders, sending chat files, cards and micro apps. Search needs a configured search provider. Leave goals, mail and computer use disabled. This limits tool registration. It does not disable dashboard routes or turn an owner into a restricted user.

```dotenv
NOUS_TOOL_ALLOWLIST=learn_fact,recall_deep,web_search,web_fetch,schedule_task,list_tasks,cancel_task,send_file,show_chart,show_web_media,ask_with_card,push_surface,compose_surface
```

**Connect two private installations**

Enable the companion, phone chat and required proof on both machines as described above. If you use a tool allowlist, add `message_nous` to it for chat and eligible background work. Before connecting, measure the separate check on both installations. The following optional command sends 60 invented drafts through the checker. Fixed rules stop some drafts locally. The configured model may charge for the others. It lists mistakes and counts false sends, needless prompts and stops.

```bash
docker compose exec -T nous python -m nous.peers.evaluate --live
```

Each installation keeps its own database and credentials. In **Settings → Between the Nouses**, select **Connect another Nous**. Browser setup supplies the dashboard login, credential key and separate command user. On a manually managed installation configure all three before connecting. Allow only the other machine to reach the private HTTPS endpoint `POST /peer/v1`. Never add owner credentials to that path at the proxy. Check that both machines can resolve each other's HTTPS name, including when a Tailscale machine is shared between accounts.

1. On the first dashboard give the other person a unique name, enter their private HTTPS origin and select who did the setup. Choose **Show a code**.
2. On the second dashboard enter a name, the first machine's HTTPS origin and the code within five minutes. On the first dashboard choose **Check connections**, verify the address and confirm.
3. Use **Check connections** to review each person's messages. In the paired app send `/between` and use the command shown for that person. Only the two connected installations can exchange messages. Each additional person needs a separate connection.

**Choose what each Nous may send**

New connections start with **Asks me first**. Choosing that you set up the other installation starts your side with **Decides itself**. Automatic checks can miss private details. Choose **Off** to stop one connection or **Pause everything** to suspend all conversations. A message already in transit may arrive. The person using an invited installation enables automatic sending from their paired phone. Dashboard changes appear in Updates.

In phone chat, send `/between` to see the names. Send `/between ask`, `/between auto` or `/between off` followed by a space and the exact name. Use `/between pause` and `/between resume` for everyone. Review each approval on a paired phone. A pending question offers buttons and a command for a typed reply. An approved answer goes through the same check. The list shows delivery, purpose and token counts. A remembered note belongs to that connection. Ask Nous to recall it by name. Other messages can be read on request for 30 days. Use the withdrawal command under a sent item to request its removal from recall. After reconnecting, use `/between reshare` followed by the name to review a batch of previous notes. Conversation messages are never replayed.

Each side can send three times per topic, 20 times per connection and 60 times across all connections per UTC day. Receiving work shares a daily budget of 90,000 tokens across connections. A terminal reply never starts another automatic turn.

You can disconnect locally even when the other machine is offline. This stops future delivery and removes received notes from recall here. Old messages stay in the history. The other machine may keep its copy until it also disconnects. Disconnect before restoring a backup. A mismatch in delivery order pauses that connection until you disconnect and pair again.

**Back up each VM**

Keep a matched, encrypted backup outside the VM. On a fresh browser installation using the default database role, run these commands from the project directory. Set `BACKUP` to a new directory on a private encrypted mount. For a [hardened database](reference/database-roles.md) use `nous_admin` for the dump and save the role configuration too.

```bash
set -e
umask 077
mkdir -m 700 "${BACKUP:?Set a new backup directory}"
docker compose stop nous nous-scorer telegram
docker compose exec -T postgres pg_dump -U nous -d nous -Fc > "$BACKUP/nous.dump"
docker compose run --rm -T --no-deps --entrypoint tar nous \
  -C / -cf - var/lib/nous/owner var/lib/nous/chat-files tmp/nous-workspace > "$BACKUP/files.tar"
docker compose exec -T postgres pg_restore --list < "$BACKUP/nous.dump" > /dev/null
tar -tf "$BACKUP/files.tar" > /dev/null
docker compose up -d postgres nous nous-scorer
```

Save the deployment version, private environment file, overrides and mounted credentials with the encrypted backup. The owner volume contains the key for stored credentials. Test restoration on an isolated VM with outbound access disabled. Restore the dump into an empty database and extract the archive into the same mounted paths with ownership and modes preserved before starting Nous. Verify login, chat history, file downloads and linked devices. Revoke devices that should no longer have access. Never run both copies with the same credentials.

For Telegram on a browser installation, add `NOUS_OWNER_ROUTE_SECRET` to the bot and its matching `NOUS_OWNER_ROUTE_SECRET_SHA256` to Nous only after **Finish setup**. Providing the owner digest before then permanently marks the installation as externally managed.

An upgrade, a used database or an installation with existing owner or provider credentials keeps its normal startup and access rules. Deleting a key or a variable does not reopen setup. The browser session grants owner access to the dashboard only on a browser-managed installation. It grants no MCP access.

#### Use your ChatGPT plan

Use this preview only on a machine you control yourself. Hosted services are outside its scope. Browser setup already separates the API and agent command users. On an externally configured installation, set `NOUS_COMMAND_USER=nous-shell` and recreate the API container before connecting. Retain this separation and keep the owner volume private. Its key and its sign-in lie side by side, so leave it out of unencrypted backups.

1. Open **Settings → Models → Continue with ChatGPT** on a PC with Python 3 and SSH access to the server. Verify the server’s SSH host key first. Your SSH account must be able to run Docker commands.
2. Download the helper. In the download directory run the command shown on the page, replacing `user@server` with your SSH destination. The helper listens on a temporary loopback port, opens your browser, then hands the sign-in to the API container over SSH. Never paste the callback or a token into chat.
3. Choose **Check sign-in**, then **List models**. Select a chat model and **Save models**. On first setup **Finish setup** sends a short test request. Background permissions start off. Enabling a permission allows the corresponding jobs to use plan credits when assigned that model, including as a backup.
4. Use **Continue with ChatGPT** for an existing registration or **Add account** for another. After 30 days without renewal, sign in again. **Disconnect** erases local credentials and attempts to revoke the session. Check ChatGPT settings if revocation could not be confirmed.

Requests send the instructions, conversation history, relevant memories and local tool results to OpenAI. This option supports text and local tools only. Nous stops an answer at the job's answer limit, counted as four bytes of text for each token, so a very long answer can end early. A plan limit pauses requests until you [review usage](https://chatgpt.com/settings/usage) and resume. Only a backup you chose can run, before the first visible answer or tool call.

#### Automated or proxy-managed installation

Copy `.env.example` to `.env`. Choose one of the examples in the Models block before the first start.

For a home server, leave keys blank and set these two lines. Use the server’s private IP and a model installed there. HTTP refuses Docker service names and 127.0.0.1. The example assumes a server already running on your network.

```dotenv
NOUS_MODEL_SERVER_URL=http://192.168.1.4:8000/v1
NOUS_MODEL_SERVER_MODEL=tiny
```

For a cloud provider use its HTTPS API base, model ID and `NOUS_MODEL_SERVER_KEY`. This server receives job text including private memories and potentially mail. For Claude, set `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`. Browser control and separate Claude Code processes still require Claude. Choose a model with tool support for chat and team work. Set context size, answer size and prices under **Models**. Smaller windows can limit the available tools. The model activity list shows which tools fit. Without an embedding model, search uses text only.

The server and default model seed the database once. Subsequent choices under **Settings → Models** apply on the next call. Use the login proxy for owner access. The autonomy switch is independent. For key changes through the page, mount the [credential file](reference/environment-variables.md) and set `NOUS_MCP_CLIENT_KEY_FILE`. An environment key stays in the environment and works only at its original address.

Other services are optional. Leave unused keys empty.

```bash
# Optional services
OPENAI_API_KEY=sk-...                 # Enables semantic search (embeddings)
BRAVE_SEARCH_API_KEY=BSA...           # Enables web_search tool

# === TELEGRAM BOT (optional) ===
TELEGRAM_BOT_TOKEN=123456:ABC-...     # From @BotFather
NOUS_ALLOWED_USERS=12345,67890        # Comma-separated Telegram user IDs

# === DATABASE (defaults work for Docker) ===
# DB_HOST=localhost
# DB_PORT=5432
# DB_USER=nous
# DB_PASSWORD=nous_dev_password
# DB_NAME=nous
```

### 1.2 Start Everything

```bash
docker compose up -d
```

This launches four containers:

| Container | Image | Port | Purpose |
|-----------|-------|------|---------|
| `nous-postgres` | `pgvector/pgvector:pg17` | 5432 | PostgreSQL + pgvector |
| `nous-agent` | Built from `Dockerfile` | 8000 | Nous agent (REST + MCP) |
| `nous-scorer` | Built from `Dockerfile` | — | Deterministic task scorer (runs every 15 minutes; reads agent records and writes only its own `scoring` tables) |
| `nous-telegram` | Built from `Dockerfile` | — | Telegram bot (chat interface) |

> The `telegram` service is optional. If `TELEGRAM_BOT_TOKEN` is not set, the container sleeps without starting the bot. To skip it entirely, run `docker compose up -d nous postgres`. That command also skips `nous-scorer`, so task scores are not recorded until you start it.

PostgreSQL initializes automatically with:
- `sql/init.sql` — Creates 3 schemas, 23 tables, 79 indexes, pgvector + pg_trgm extensions
- `sql/seed.sql` — Seeds default agent, 6 cognitive frames, 4 guardrails
- `sql/migrations/010_subtasks.sql` — Subtask and schedule tables

### 1.3 Verify

```bash
# Health check
curl http://localhost:8000/health
# Expected: {"status":"healthy"}

# Agent status
curl http://localhost:8000/status

# Check logs
docker logs nous-agent
```

### 1.4 Chat

```bash
# Single message
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -H "X-Nous-Owner-Secret: $NOUS_OWNER_ROUTE_SECRET" \
  -d '{"message": "Hello, who are you?"}'

# Streaming (SSE)
curl -X POST http://localhost:8000/chat/stream \
  -H "Content-Type: application/json" \
  -H "X-Nous-Owner-Secret: $NOUS_OWNER_ROUTE_SECRET" \
  -d '{"message": "What can you do?"}'
```

The secret header is required when `NOUS_OWNER_ENTRY_MODE=enforce` (see [environment variables](reference/environment-variables.md)).

---

### Memory search

For a new installation, set the embedding URL and model from the example in `.env.example` before starting. The first choice applies automatically only when there are no stored texts. Existing OpenAI users can leave all settings alone.

To change an existing installation, open **Settings → Models → Memory search**. Save a server above it, enter its embedding model and choose **Test and count texts**. Only the two test strings go to the server before confirmation. Check the address, the number of texts that will be shortened and the space needed. Starting sends stored memories, including private mail, to the chosen server.

Keep both servers available until the switch. If the previous server goes offline, text search still works. Nous resumes interrupted work after a restart. A failed batch retries after 1, 3 and 9 seconds before pausing. Check access and free space, then retry or choose **Stop the change** to keep the current model.

At 59,000 texts allow about 692 MiB for two sets of raw vectors, roughly 0.5 to 1 GiB for indexes, and additional space for table updates and the PostgreSQL write-ahead log. Indexes build one at a time. The old index and tables can grow until the next cleanup.

Confirm search thresholds after checking your own examples. Until then admission only observes, possible duplicates stay and automatic merges, graph links, clusters, profile changes and reminder matches pause. While the previous vectors remain, **Go back** restores that model and its thresholds. Check the destination and the number of new, changed or missing texts to send. Removing the previous vectors ends this option and makes room for another model.

## 2. Local Development Setup

### 2.1 Start Postgres Only

```bash
docker compose up -d postgres
```

### 2.2 Install Dependencies

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

### 2.3 Configure Environment

Create `.env` in the project root (same format as above). For local dev, set:

```bash
DB_HOST=localhost
```

### 2.4 Run Nous

```bash
uv run python -m nous.main
```

### 2.5 Run Tests

```bash
# Requires Postgres running
uv run pytest tests/ -v
```

---

## 3. Telegram Bot (Optional)

The Telegram bot runs as a separate container in docker-compose, connecting to the Nous REST API over the internal Docker network.

**Docker (included in `docker compose up`):**

Set `TELEGRAM_BOT_TOKEN` and optionally `NOUS_ALLOWED_USERS` in your `.env` file. The bot starts automatically alongside the agent.

To run only the agent without the bot:

```bash
docker compose up -d nous postgres
```

This also skips `nous-scorer`; add it to the command if you want task scores recorded.

**Local development (standalone):**

```bash
export TELEGRAM_BOT_TOKEN=123456:ABC-...    # From @BotFather
export NOUS_API_URL=http://localhost:8000    # Nous REST API URL
export NOUS_ALLOWED_USERS=12345,67890       # Optional: restrict access

uv run python -m nous.telegram_bot
```

---

## 4. Environment Variables Reference

### Legend

| Symbol | Meaning |
|--------|---------|
| **Required** | Nous will not function correctly without this |
| **Recommended** | Significantly enhances capabilities |
| **Optional** | Tuning, additional features, or advanced config |

---

### 4.1 Database Connection

These variables are **unprefixed** to share a single `.env` file with docker-compose.

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `DB_HOST` | `localhost` | **Required** | PostgreSQL hostname. Set to `postgres` inside Docker (handled by docker-compose). |
| `DB_PORT` | `5432` | Optional | PostgreSQL port. |
| `DB_USER` | `nous` | Optional | Database username. Must match the user created in PostgreSQL. |
| `DB_PASSWORD` | `nous_dev_password` | **Required** | Database password. Change this in production. |
| `DB_NAME` | `nous` | Optional | Database name. |

---

### 4.2 API Keys & Authentication

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `ANTHROPIC_API_KEY` | `""` | For Claude | Anthropic API key for Claude inference. Used as `x-api-key` header. |
| `OPENAI_API_KEY` | `""` | Optional | Key for the original OpenAI embedding model. A compatible server uses its own key instead. |
| `BRAVE_SEARCH_API_KEY` | `""` | **Recommended** | Brave Search API key. Enables the `web_search` agent tool. Without this, the tool is unavailable. |
| `GITHUB_TOKEN` | `""` | Optional | GitHub personal access token. Used by knowledge extraction features. |

---

### 4.3 Agent Identity

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_AGENT_ID` | `nous-default` | Optional | Unique identifier for this agent instance. All data (decisions, memories, episodes) is scoped to this ID. Change for multi-agent deployments. |
| `NOUS_AGENT_NAME` | `Nous` | Optional | Display name shown in responses and logs. |
| `NOUS_IDENTITY_PROMPT` | *(built-in, see below)* | Optional | System prompt prefix injected at the start of every conversation. Defines the agent's personality, available tools, and behavioral guidelines. Override to fully customize agent behavior. |

**Default identity prompt:**
> You are Nous, a cognitive AI agent that learns from experience. You record decisions with reasoning (record_decision), extract and store facts (learn_fact), search all memory types (recall_deep), and create guardrails (create_censor). Be concise, honest, and thoughtful. When you make a choice, record it. When you learn something new, store it as a fact.

---

### 4.4 LLM Configuration

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_MODEL` | `claude-sonnet-5-6` | Optional | Claude model for interactive chat. Any Anthropic model ID works. |
| `NOUS_BACKGROUND_MODEL` | `claude-sonnet-5-6` | Optional | Model for background tasks (episode summarization, fact extraction, sleep reflection). Can use a cheaper model to reduce costs. |
| `NOUS_MAX_TOKENS` | `4096` | Optional | Maximum output tokens per LLM response. |
| `NOUS_MAX_TURNS` | `10` | Optional | Maximum tool-use loop iterations per conversation turn. Prevents runaway tool loops. |
| `NOUS_API_BASE_URL` | `https://api.anthropic.com` | Optional | Anthropic API base URL. Change for proxies or custom endpoints. |
| `NOUS_API_TIMEOUT_CONNECT` | `10` | Optional | HTTP connection timeout in seconds for Anthropic API calls. |
| `NOUS_API_TIMEOUT_READ` | `120` | Optional | HTTP read timeout in seconds for Anthropic API calls. Long to accommodate streaming. |

---

### 4.5 Extended Thinking

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_THINKING_MODE` | `off` | Optional | Extended thinking control. `off` = disabled, `adaptive` = model decides, `manual` = fixed budget. |
| `NOUS_THINKING_BUDGET` | `10000` | Optional | Token budget for extended thinking in `manual` mode. Must be >= 1024 and < `NOUS_MAX_TOKENS`. |
| `NOUS_EFFORT` | `medium` | Optional | How much the model thinks and writes, on every request the agent runner builds. One of: `low`, `medium`, `high`, `xhigh`, `max`. `high` is left out for models whose API default is already `high` (Opus 5.5 and Haiku 5.5 default to `medium`). |

---

### 4.6 Server & Networking

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_HOST` | `0.0.0.0` | Optional | Server bind address. `0.0.0.0` listens on all interfaces. |
| `NOUS_PORT` | `8000` | Optional | HTTP port for REST API and MCP server. |
| `NOUS_LOG_LEVEL` | `info` | Optional | Python logging level. One of: `debug`, `info`, `warning`, `error`. |
| `NOUS_WORKSPACE_DIR` | `/tmp/nous-workspace` | Optional | Working directory for the `bash` and `write_file` tools. Created automatically if it doesn't exist. |

---

### 4.7 Embeddings

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_EMBEDDING_SERVER_URL` | empty | Optional | Embeddings API base including the version. Use HTTPS or the private IP of a home server. |
| `NOUS_EMBEDDING_SERVER_MODEL` | empty | Optional | Model ID as served at that address. |
| `NOUS_EMBEDDING_SERVER_KEY` | empty | Optional | Key sent only to this server. |
| `NOUS_EMBEDDING_SERVER_LIMIT` | 512 | Optional | Input tokens, estimated at three UTF-8 bytes per token including the prefix. Use the model’s actual limit because some servers cut text silently. |
| `NOUS_EMBEDDING_SERVER_QUERY_PREFIX`, `NOUS_EMBEDDING_SERVER_DOCUMENT_PREFIX` | empty | Optional | Prefix each question or stored text. Quote a trailing space. |
| `NOUS_EMBEDDING_MODEL` | `text-embedding-3-small` | Optional | OpenAI embedding model name. Must match `NOUS_EMBEDDING_DIMENSIONS`. |
| `NOUS_EMBEDDING_DIMENSIONS` | `1536` | Optional | Embedding vector dimensions. Must match the database `vector(N)` column size and the chosen model's output dimensions. |

---

### 4.8 Database Pool Tuning

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_DB_POOL_SIZE` | `10` | Optional | SQLAlchemy async connection pool size. Increase for higher concurrency. |
| `NOUS_DB_MAX_OVERFLOW` | `5` | Optional | Maximum overflow connections beyond pool size. Total capacity = pool_size + max_overflow. |

---

### 4.9 Event Bus & Handlers

The event bus powers background processing. Disabling the bus disables all handlers.

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_EVENT_BUS_ENABLED` | `true` | Optional | Master switch for the async event bus. When disabled, no background handlers run. Events still persist to the database via `Brain.emit_event`. |
| `NOUS_EPISODE_SUMMARY_ENABLED` | `true` | Optional | Auto-generate structured summaries for completed episodes using the background LLM model. |
| `NOUS_FACT_EXTRACTION_ENABLED` | `true` | Optional | Auto-extract facts from conversation turns using the background LLM model. |
| `NOUS_SLEEP_ENABLED` | `true` | Optional | Enable sleep/reflection mode. When idle, Nous reviews decisions, prunes stale censors, compresses old episodes, reflects on patterns, and generalizes facts. |
| `NOUS_DECISION_REVIEW_ENABLED` | `true` | Optional | Periodic sweep of unreviewed decisions. Uses the background LLM model to assess outcomes. |
| `NOUS_DECISION_SWEEP_INTERVAL` | `3600` | Optional | Seconds between decision review sweeps. Default: 1 hour. |
| `NOUS_TEMPORAL_CONTEXT_ENABLED` | `true` | Optional | Include recent conversation context in frame selection for temporal awareness. |

---

### 4.10 Session & Sleep Management

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_SESSION_TIMEOUT` | `1800` | Optional | Seconds of inactivity before a session is auto-cleaned. Default: 30 minutes. |
| `NOUS_SLEEP_TIMEOUT` | `7200` | Optional | Seconds of inactivity before entering sleep mode (reflection). Default: 2 hours. |
| `NOUS_SLEEP_CHECK_INTERVAL` | `60` | Optional | Seconds between sleep eligibility checks. |

---

### 4.11 MCP Server

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_MCP_ENABLED` | `true` | Optional | Enable the MCP (Model Context Protocol) server at `/mcp`. Exposes tools: `nous_chat`, `nous_recall`, `nous_status`, `nous_teach`, `nous_decide`. |

---

### 4.12 Web Tools

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_WEB_SEARCH_DAILY_LIMIT` | `100` | Optional | Maximum web searches per day. Resets at 00:00 UTC. |
| `NOUS_WEB_FETCH_MAX_CHARS` | `10000` | Optional | Default maximum characters returned by the `web_fetch` tool. |

---

### 4.13 Tool Execution

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_TOOL_TIMEOUT` | `120` | Optional | Maximum seconds for any single tool execution (bash, read_file, etc.). |
| `NOUS_KEEPALIVE_INTERVAL` | `10` | Optional | Seconds between keepalive events during long-running tool execution. Must be less than `NOUS_TOOL_TIMEOUT`. |

---

### 4.14 Context Compaction (Layer 1: Tool Pruning)

Controls how old tool results are compressed in conversation history to save tokens.

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_TOOL_PRUNING_ENABLED` | `true` | Optional | Enable automatic trimming of old tool results in message history. |
| `NOUS_TOOL_SOFT_TRIM_CHARS` | `4000` | Optional | Maximum characters to keep in a soft-trimmed tool result. |
| `NOUS_TOOL_SOFT_TRIM_HEAD` | `1500` | Optional | Characters preserved from the start of trimmed tool output. |
| `NOUS_TOOL_SOFT_TRIM_TAIL` | `1500` | Optional | Characters preserved from the end of trimmed tool output. Head + Tail must be < `NOUS_TOOL_SOFT_TRIM_CHARS`. |
| `NOUS_TOOL_HARD_CLEAR_AFTER` | `6` | Optional | Number of turns after which tool results are completely removed from history. |
| `NOUS_KEEP_LAST_TOOL_RESULTS` | `2` | Optional | Minimum number of recent tool results always preserved (never pruned). |

---

### 4.15 Context Compaction (Layer 2: History Compaction)

Experimental. Compresses full conversation history when token count exceeds threshold.

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_COMPACTION_ENABLED` | `false` | Optional | Enable knowledge extraction and history compaction. Disabled by default (experimental). |
| `NOUS_COMPACTION_THRESHOLD` | `100000` | Optional | Token count threshold that triggers history compaction. |
| `NOUS_KEEP_RECENT_TOKENS` | `20000` | Optional | Number of recent tokens preserved during compaction. Older messages are summarized. |

---

### 4.16 Subtasks & Scheduling

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_SUBTASK_ENABLED` | `true` | Optional | Enable the background subtask worker pool. Allows Nous to spawn independent tasks. |
| `NOUS_SUBTASK_WORKERS` | `2` | Optional | Number of async worker tasks polling the subtask queue. |
| `NOUS_SUBTASK_POLL_INTERVAL` | `2.0` | Optional | Seconds between subtask queue polls. |
| `NOUS_SUBTASK_DEFAULT_TIMEOUT` | `120` | Optional | Default timeout in seconds for subtasks that don't specify one. |
| `NOUS_SUBTASK_MAX_TIMEOUT` | `600` | Optional | Maximum allowed subtask timeout. Subtasks requesting more are capped here. |
| `NOUS_SCHEDULE_ENABLED` | `true` | Optional | Enable the task scheduler for recurring and one-shot scheduled tasks. |
| `NOUS_SCHEDULE_CHECK_INTERVAL` | `60` | Optional | Seconds between schedule checks for due tasks. |

---

### 4.17 Telegram Notifications (Subtask Results)

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_TELEGRAM_BOT_TOKEN` | `None` | Optional | Telegram bot token for sending subtask completion notifications. Not the same as the standalone Telegram bot. |
| `NOUS_TELEGRAM_CHAT_ID` | `None` | Optional | Telegram chat ID to receive subtask notifications. Required if `NOUS_TELEGRAM_BOT_TOKEN` is set. |

---

### 4.18 Telegram Bot

Used by the `telegram` container in docker-compose and by `python -m nous.telegram_bot` when running standalone. These are read directly from `os.environ`, not from the Settings class.

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `TELEGRAM_BOT_TOKEN` | — | **Required** | Telegram bot token from @BotFather. The bot uses long-polling to receive messages. Without this, the bot exits on startup. |
| `NOUS_API_URL` | `http://localhost:8000` | Optional | Base URL of the Nous REST API the bot connects to. In Docker, this is set to `http://nous:8000` automatically by docker-compose. |
| `NOUS_ALLOWED_USERS` | `""` (allow all) | Optional | Comma-separated Telegram user IDs allowed to interact. Empty = unrestricted access. Set this in production to prevent unauthorized use. |

---

### 4.19 Brain Tuning

| Variable | Default | Required | Description |
|----------|---------|----------|-------------|
| `NOUS_AUTO_LINK_THRESHOLD` | `0.85` | Optional | Cosine similarity threshold for auto-linking related decisions in the knowledge graph. |
| `NOUS_AUTO_LINK_MAX` | `3` | Optional | Maximum number of auto-links created per decision. |
| `NOUS_QUALITY_BLOCK_THRESHOLD` | `0.5` | Optional | Minimum quality score for decisions. Deliberation is blocked below this threshold. |

---

## 5. Architecture Overview

![Nous Architecture](nous-architecture.png)

### Schemas

| Schema | Tables | Purpose |
|--------|--------|---------|
| `nous_system` | 5 | Agent registry, cognitive frames, events, identity, migrations |
| `brain` | 8 | Decisions, reasoning, knowledge graph, guardrails, calibration |
| `heart` | 10 | Episodes, facts, procedures, censors, working memory, subtasks, schedules |

---

## 6. REST API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/chat` | Send a message, get a response |
| `POST` | `/chat/stream` | SSE streaming chat |
| `DELETE` | `/chat/{session_id}` | End a conversation session |
| `GET` | `/status` | Agent status, memory stats, calibration |
| `GET` | `/health` | Health check (DB connectivity) |
| `GET` | `/decisions` | List recent decisions |
| `GET` | `/decisions/{id}` | Decision detail |
| `GET` | `/decisions/unreviewed` | Decisions needing review |
| `POST` | `/decisions/{id}/review` | Submit external review |
| `GET` | `/episodes` | List recent episodes |
| `GET` | `/facts?q=query` | Search facts |
| `GET` | `/censors` | Active censors/guardrails |
| `GET` | `/frames` | Available cognitive frames |
| `GET` | `/calibration` | Calibration report |
| `GET` | `/identity` | Agent identity sections |
| `PUT` | `/identity/{section}` | Update identity section |
| `POST` | `/reinitiate` | Reset and re-initiate identity |
| `GET` | `/subtasks` | List subtasks |
| `GET` | `/subtasks/{id}` | Subtask detail |
| `DELETE` | `/subtasks/{id}` | Cancel a subtask |
| `GET` | `/schedules` | List schedules |
| `POST` | `/schedules` | Create a schedule |
| `DELETE` | `/schedules/{id}` | Deactivate a schedule |

Routes that change state or start work require a secret: the owner's or the proxy's for most, and the route's own row in the [REST reference](reference/rest-api.md) says which. Chat checks as `NOUS_OWNER_ENTRY_MODE` says; the companion routes under `/a2ui` apply their own checks.

---

## 7. Agent Tools

Tools available to the agent during conversations:

| Tool | Description |
|------|-------------|
| `record_decision` | Record a decision with confidence level and reasoning |
| `recall_deep` | Search across all memory types (decisions, facts, episodes, procedures); with `hours`, list recent conversations |
| `learn_fact` | Store a new fact in semantic memory |
| `create_censor` | Create a guardrail censor (warn/block triggers) |
| `bash` | Execute shell commands in the workspace |
| `read_file` | Read file contents from the workspace |
| `write_file` | Write or create files in the workspace |
| `web_search` | Search the web via Brave API (requires `BRAVE_SEARCH_API_KEY`) |
| `web_fetch` | Fetch and extract content from a URL |
| `spawn_task` | Spawn a background subtask (requires `NOUS_SUBTASK_ENABLED`) |
| `schedule_task` | Create a one-shot or recurring scheduled task |
| `list_tasks` | List active subtasks and schedules |
| `cancel_task` | Cancel a running subtask or deactivate a schedule |

---

## 8. Minimal Production Configuration

A production `.env` file with security-conscious defaults:

```bash
# Authentication
ANTHROPIC_API_KEY=sk-ant-...

# Database (change password!)
DB_PASSWORD=<strong-random-password>

# Embeddings (strongly recommended)
OPENAI_API_KEY=sk-...

# Web search (optional)
BRAVE_SEARCH_API_KEY=BSA...

# Telegram bot (optional)
TELEGRAM_BOT_TOKEN=123456:ABC-...
NOUS_ALLOWED_USERS=12345

# Agent identity
NOUS_AGENT_ID=prod-nous
NOUS_AGENT_NAME=Nous

# Logging
NOUS_LOG_LEVEL=warning

# Security: restrict workspace
NOUS_WORKSPACE_DIR=/app/workspace
```

---

## 9. Stopping & Cleanup

```bash
# Stop all containers
docker compose down

# Stop and remove data (fresh start)
docker compose down -v
```

The `-v` flag removes the `pgdata` volume, wiping all stored memories, decisions, and episodes. Omit it to preserve data across restarts.
