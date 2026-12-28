# A second instance for one member

Use a separate database, login, workspace, Telegram bot and provider accounts. The owner operates the server and can read stored data. Tell the member before enabling access. Begin with a private test account.

## Prepare

1. Back up the cluster and check the [owner database roles](database-roles.md). The owner must use `nous_app`. **Initialization removes PUBLIC CONNECT on every non-template database in this cluster.** Check for clients relying on that grant and grant each its own access first. The script leaves host authentication rules alone. Run it only on a server you administer.
2. Supply the variables below through a private operator environment outside the checkout. Do not print resolved Compose configuration. Use a separate provider account with a hard monthly cap. Give the bot a private sender and use the same bot for scheduled delivery.
3. Use Bash on the Docker host. Set `PG_CONTAINER` to the existing PostgreSQL container. Use a dedicated project and the optional Compose file on its own so updates cannot recreate the owner's services.

| Operator variable | Value |
|---|---|
| `MEMBER_IMAGE` | Same immutable image reference or local image ID as the owner |
| `MEMBER_DB_PASSWORD` | Fresh output of `openssl rand -hex 24` |
| `MEMBER_CHAT_PROOF`, `MEMBER_CHAT_DIGEST` | Fresh output of `openssl rand -hex 32` and its hex SHA-256, computed without a trailing newline |
| `MEMBER_BOT_TOKEN`, `MEMBER_CHAT_ID` | Separate bot and its one allowed private sender |
| `MEMBER_MODEL_KEY`, `MEMBER_EMBEDDING_KEY`, `MEMBER_SEARCH_KEY` | Separate Anthropic, OpenAI and Brave credentials |
| `MEMBER_MODEL`, `MEMBER_BACKGROUND_MODEL` | Available chat model and a cheaper model for summaries and fact extraction |
| `MEMBER_DB_NETWORK` | Optional dedicated bridge name, default `nous-member-db` |

## Start once

```bash
member_compose() {
    docker compose --env-file /dev/null -p nous-member -f docker-compose.member.yml --profile member "$@"
}
export MEMBER_DB_NETWORK=${MEMBER_DB_NETWORK:-nous-member-db}
docker network create "$MEMBER_DB_NETWORK"
docker network connect --alias member-postgres "$MEMBER_DB_NETWORK" "$PG_CONTAINER"
scripts/ops/member_db.sh init "$PG_CONTAINER"
member_compose up -d --wait member-api
scripts/ops/member_db.sh finish "$PG_CONTAINER"
member_compose up -d member-telegram
```

Stop on any error. Initialization refuses existing names. Inspect a partial setup before retrying. The API runs normal migrations, checks the seed and sets the agent's initiation flag. Finish removes temporary schema creation rights, transfers two functions to the administrator and tests the four database logins in both directions. Keep the bot stopped until all checks pass. No separate scorer or reader runs here.

The API has no published port. Its two bridges connect it to the bot and database. Reattach a recreated PostgreSQL container with the network connect command. Normal Internet access remains available. There is no host firewall isolation of the LAN or published host ports. The member has no shell tool and web page fetch rejects private addresses.

## Verify and update

Run `scripts/ops/member_db.sh check "$PG_CONTAINER"` after any change to roles or databases. Remember to remove PUBLIC CONNECT on new databases too. Check that a private test chat can recall a new fact, that the scheduled reply goes to that chat, and that another sender gets no turn. Ten active reminders are allowed, with at least an hour between runs of each recurring schedule. No dashboard, connected home tools or sharing are enabled.

Back up `nous_member` and its two volumes separately. For updates set the new matching image, stop just the member bot, run `member_compose up -d --wait member-api`, repeat the check and start the bot. Tool list and member policy changes require restart. Use `member_compose stop` to take this instance offline without removing data.
