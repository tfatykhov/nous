# The separate boxes (F125)

## Internet for each goal

**Rebuild and restart the gate first.** Run `docker compose --profile box build` and restart the gate with the rebuilt image before setting any goal or default to **Only these sites** or **Off**. An older gate rejects version 3 and keeps its last valid settings. A goal can stay online even while the dashboard shows **Off**.

In **Limits > Sandbox**, choose the default for new goals. Existing goals start open. A goal's **Sandbox** section lets the owner change it and see reached and refused sites from the last seven days of available gate logs. Check each preset against real traffic before relying on it. Saving a preset saves the names themselves.

- **Open** keeps the usual address and home network checks.
- **Only these sites** checks the requested CONNECT or HTTP host before DNS lookup. A list may contain 200 names. Case and a final dot are ignored. `*.example.org` matches subdomains only. Other names and IP literals receive `X-Gate: not_allowed`. All address checks still apply after lookup.
- **Off** returns `X-Gate: offline` and disables repository access, command relays and sandbox service calls for that goal. Nous's own web tools are separate.

The gate logs the goal, requested `name` and `verdict` for each connection. A refusal does not request approval. The gate checks active connections again when settings change. While all goals are open, the writer keeps `gate.json` at version 2. Version 3 adds `net` and `allow` to every goal next to `home_open`. The gate reads both versions.

### Preset checks

On 2026-12-18 an isolated gate allowed all 29 connections in a live download check across the eight presets. The checks covered a Python wheel, a Rust crate, an npm tarball, Go module archives and checksums, signed Debian and Ubuntu repository metadata, a Docker Hub image layer, Hugging Face model data, and GitHub source and release files. The first run also showed why Docker Hub needs `production.cloudfront.docker.com` and GitHub releases need `release-assets.githubusercontent.com`. Both are redirect destinations. Existing saved lists need these names added manually if those downloads fail.

CDNs can vary by region and artifact. To check a preset again, use a test goal with only that preset, fetch the artifact, and review the goal's reached and refused sites. Confirm the download succeeded as well as checking the gate verdict.

## Standing access for new goals

In **Limits > Team**, turn on **Let goals use configured resources** and confirm once.
New contained goals created by the owner can use an enabled box and keyed relays on the public network.
The goal tool grants feature and tool guard must also be enabled for goals to inherit background tools.
Sends to the owner follow the existing background-send setting and recipient checks.
Each MCP server must allow background work and the individual tool must be allowed.
Turning the setting off withdraws inherited access. Existing explicit grants keep their own controls.
Goals created before enrollment keep their original permissions.

In the configured private Telegram owner chat, try "Start a goal to research this week's releases"
or "Make a narrated video about Saturn and send it here." Use `/goal` followed by an objective
when you want to delegate explicitly. Keep **Let Nous form a team for a goal** enabled if Nous
should also decide when to form a team. Solo goals can delegate a box-only task without forming one.
Provider credentials stay on the host.

Containers beside Nous in which the teams of goals can run shell commands. They are off: their services run only with the compose profile `box`, the owner's switch is on the Sandbox tab of Limits and tools, each goal with a team has its own on its page (with its home network and its repositories), and the boxes, the gate and the relay refuse everything while a host value that they need is empty.

There are two boxes. A box holds one goal at a time, and its container starts again before it takes another. Any number of goals may use them; two can run commands at the same moment, and a third waits.

## Credentialed services

### Run a CLI with an assigned credential

In **Integrations → Sandbox services**, choose **CLI relay**. An enabled relay is available for assignment by coordinators of sandbox-enabled team goals belonging to this Nous agent. Existing file services require an explicit mode change to enable this permission. The coordinator finds names in `team_status` and assigns one with `task_assign(relay="gemini", ...)` alongside `set:box`.

For Gemini CLI, configure the following fields, then use **Set key** to enter the Google API key:

| Field | Example |
| --- | --- |
| Name | `gemini` |
| HTTPS origin | `https://generativelanguage.googleapis.com` |
| Credential header | `x-goog-api-key` |
| CLI key variable | `GEMINI_API_KEY` |
| CLI base URL variable | `GOOGLE_GEMINI_BASE_URL` |
| Allowed POST target | `/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse` |

Each target is exact, including its model and query. Choose a model your provider account supports. The command receives a random token and a loopback address. The host checks the live task, goal, and credential revision for each request and attaches the provider key to the approved destination. Ending the command closes its listener. Pausing or ending the goal, removing the permission, or changing the key prevents subsequent forwarding. An already accepted provider request can still incur a charge.

With Gemini CLI installed and API-key authentication selected, run `gemini -m gemini-2.5-flash -p "Reply with OK"` through `box_run`. CLI 0.72.0 requires workspace trust for a fresh headless session. In an intentionally trusted task directory, `GEMINI_CLI_TRUST_WORKSPACE=true` selects that behavior for the command. The local compatibility test sets `security.auth.selectedType` to `gemini-api-key` in a fresh CLI settings file. No provider key belongs in that file.

For video jobs, add `/v1beta/interactions` as a POST target and enable **Allow GET requests to any path on this provider origin**. After saving, assign the updated relay to a new task. The member can POST to start a job and GET the returned interaction path through the same loopback endpoint using the same task token. This setting authorizes reads of every resource accessible to the provider credential on that origin, including jobs created by other tasks. Existing relays start with GET disabled. A relay that allows every method on any path can also let a member create new credentials at the provider (API keys, signed URLs, webhooks); only the relay key itself is filtered from replies, and a credential made this way keeps working after the key is rotated or the relay is removed. Allow such a relay only for a provider account whose other credentials you can revoke.

POST requests accept JSON objects up to 1 MiB. GET requests have no body and may return binary files. Each assigned run can attempt up to 32 forwarded requests for its credential, including polls, downloads and retries. Responses are buffered up to the configured limit (at most 10 MiB). Requests to other origins and provider redirects are refused. A provider's refusal (a 4xx status) reaches the command with its own status and error text, so the member can correct its request; a provider failure (5xx), a timeout, an oversized reply or a reply that echoes the key is `502 {"error":"provider unavailable"}`. Gemini's multi-speaker TTS, for example, refuses a request whose text parts do not each carry `speechMetadata.speaker`. Deploy migrations 132 and 133 and rebuild the Nous app and both box images. GET support uses the existing relay definition and requires no additional migration or environment setting.

### Deliver a file from a fixed operation

In **Integrations → Sandbox services**, an owner can configure a fixed HTTPS POST operation and store or replace its API key. The operation has one text input, represented by a whole JSON string value of `{{input}}`. Fix the endpoint, model and other options when saving the definition. Set the header name the provider expects, such as `x-goog-api-key` or `Authorization`. Enter the corresponding header value using **Set key**. A service can return raw bytes with the configured MIME type, or a JSON response with a base64 field selected by a path such as `candidates.0.content.parts.0.inlineData.data`. Choose the extension and MIME type for the bytes the provider actually delivers. For raw PCM, keep the PCM and use the provider's sample format when converting it in the box.

The host must mount its existing credential encryption key read-only into Nous and set `NOUS_MCP_CLIENT_KEY_FILE` to that container path. It holds 32 random bytes encoded as base64. Back it up separately from the database. Migration 131 stores encrypted provider keys, operation definitions, and request claims. To move a key out of a workspace secrets folder, enter it through **Set key**, verify the intended consumer, then retire the old file according to your rotation process. Existing workspace files stay under owner control.

Grant the operation on the goal's page and enable its sandbox. Assign the named tool (for example `mcp__-svc__speech`) with `set:box`. The member calls it with `{"input":"Read this sample"}`. Nous attaches the credential on the host, checks the returned bytes and writes them to the box. The receipt includes the path, byte count and SHA-256. Pass the returned path to `box_keep` to keep the file in the task output. Files in a goal's box are accessible to its other members.

Each run can submit one request per service. Input is limited to 4,096 UTF-8 bytes. The owner sets the output cap (up to 10 MiB) and timeout (up to 120 seconds). A sent request can incur a charge even if the provider times out or the sandbox goes away. Review the provider outcome before assigning another run. Rotating a key or changing the operation requires a fresh goal grant. Changing the endpoint or authentication header also requires a new key entry.

## The parts

| Service | Program | What it does |
|---|---|---|
| `nous-box1`, `nous-box2` | `box/server.py` | Runs one command per request as the goal's user in the goal's folder, and ends everything below it. Takes requests on a unix socket that only root may open; the application's side is `nous/box/` |
| `nous-gate` | `box/gate.py` | The web proxy of the boxes, their only way to a network. Looks names up itself and connects to the address it checked. Never the server itself, docker's networks, private networks other than the home subnet, link-local addresses or the never list; the home subnet when the owner's settings say open |
| `nous-keeper` | `box/keeper.py` | Snapshots of each goal's files into its store, and restore into a new folder. No network |
| `nous-relay` | `box/relay.py` | git over http for the repositories a goal has at one code host. It holds the key; a push may only create branches under `nous-box/`, and change, also by force, those under `nous-box/<goal>/` of the box's own goal (`g12`); no branch is deleted. A name whose second part reads as a goal's key in any spelling (`nous-box/G7/x`, `nous-box/g7`) is refused unless it is under the box's own `nous-box/<goal>/`, so no goal can make a branch that another goal opens or merges. Where the owner allowed it, it also opens and merges a goal's pull requests (see Pull requests) |
| host | `scripts/ops/nous-sbx-guard` | Firewall rules for the bridges, put in force before docker and again each minute |

The images (`box/Dockerfile`) are built from the folder `box/` alone and hold neither Nous nor its data. The boxes' image has the tools a command may use, the other three are one small image under three names. They are tagged with `NOUS_BUILD_COMMIT` and are never pulled from a registry. The services are ordinary compose services, never swarm services.

Everything starts closed and opens when its own checks have passed. A check passes only on a timeout: the canary port, a port of a process of the server itself, must not answer.

## Goals

| What | How it is kept apart |
|---|---|
| Files | The user of goal G-0012 has the number 20012 (goals 1 to 9999). `/work/g12` is root's with the goal's group, 0710; below it `files` is the goal's, and `id` holds the goal's id. A folder with another id is refused (`other_goal`) |
| Processes, ports, `/tmp`, shared memory | A box holds one goal, and ends before it takes another. Each box has a network of its own |
| The way out | Gate and relay listen on the device of each box's network, know the box by its address there, and the goal by the `place.json` that the box's server writes. A connection whose box is not certain is refused (`no_place`) |
| Snapshots | One goal at a time, by a child that is the goal's user |

A goal keeps its box for two minutes after its last call. Two goals share the room of the work file system.

## Networks and volumes

| Network | Bridge | Who |
|---|---|---|
| `box1-in`, `box2-in` (internal) | `nous-sbx1`, `nous-sbx2` | one box each, gate (alias `gate`), relay (alias `relay`) |
| `box-out` | `nous-gate0` | gate |
| `relay-out` | `nous-rel0` | relay |

The guard knows the networks by these bridge names; every bridge whose name begins with `nous-sbx` is a box's. Subnets and gateways are docker's own: the checks ask the first address of each network.

| Volume | Written by | Read by |
|---|---|---|
| `nous-box1-sock`, `nous-box2-sock` | box `/run/nous-box` | application `/run/nous-boxes/<number>` |
| `nous-box-conf` | application `/run/nous-boxes-conf` | gate, keeper, relay `/conf` |
| `nous-box1-status`, `nous-box2-status` | box `/status` | gate, keeper, relay `/boxes/<number>`, application `/run/nous-boxes-status/box<number>` |
| `nous-gate-status` | gate `/status-gate` | application `.../gate` |
| `nous-keeper-status` | keeper `/status-keeper` | boxes `/keeper`, application `.../keeper` |
| `nous-relay-status` | relay `/status-relay` | application `.../relay` |
| `BOX_WORK_DIR` | boxes and keeper `/work` | |
| `BOX_STORE_DIR` | keeper `/store` | |

Every reader mounts with `nocopy`, so that a new volume gets its owner from the image of its writer, whichever container is made last. The application mounts all but its settings folder read-only; while the profile is off the volumes are empty.

## Files

The formats are in the first lines of each program.

| File | Written by | What it says |
|---|---|---|
| `/conf/gate.json` | application | on, home open, the goals and whether home is open to each, block list, bytes out per hour. Older than ten minutes, missing or broken: the home subnet is closed |
| `/conf/relay.json` | application | the goals and their repositories, from version 3 those each may merge in, and from version 4 those its team made. Older than ten minutes, missing or broken (a goal's rows naming one repository in two spellings break it): the relay forwards nothing |
| `/conf/keeper/<id>.json` | application | one request each: take a snapshot, restore |
| `box.json`, `place.json` | box | open and why not, the goal, commands; for gate, relay and keeper: the box's address, the goal it holds, commands |
| `gate.json`, `gate.log` | gate | the last round of checks, `home` (`open`, `closed_by_owner`, `closed_by_check`, `closed_by_settings`, `closed_by_host`, `closed`) and since when; one line per connection, with its box and goal |
| `status.json`, `snapshots-g12.json` | keeper | whether it is ready, a row for each goal, answers, problem; the snapshots of a goal. Root's alone: the folder is 0700, its files 0600, read by the boxes' servers and the application. Without a keeper that is ready, and while its folder has another owner or mode, no command runs |
| `relay.json`, `relay.log` | relay | the last round of checks, the state of the list, whether pull requests are on (`api`), the account of its key (`login`, null until read); one line per request, with its box and goal, and for a pull request its number and sha |
| `made.json` | relay | beside its status file, on the status volume: `made`, each repository the relay made, and for which goal; `pending`, a name the host said was free with its goal and a random nonce, written before the create (a later call of that goal takes it only once it exists, private, of the key's account and with the description `nous made <nonce>` exactly; otherwise it becomes taken; a retry sends the same nonce, and a refused or unfinished create keeps the entry, as an earlier one may still land); `taken`, a name found existing that the relay did not make, refused (`made_taken`) for every goal from then on. Names in lower case. It is read only when the relay starts and rewritten whole from its memory, so freeing a taken name means editing the file while the relay is stopped. Unreadable or broken, or a pending entry that could not be written (no create then): every made repository is refused (`made_record`), and the file is never written over |

A status file stays after its container was stopped: a reader looks at its time first. The words for the settings and the list can be a minute old. The box's answer to `health` is the state of the box's checks; a command may still be refused.

## Host values

In the host's `.env`; none has an address as default. Empty: the program that needs it refuses everything; `BOX_NEVER`, `BOX_SERVER_ALL`, `BOX_MEMORY` and `BOX_CPUS` may be empty. The other limits are fixed in the compose file.

| Value | Example | Goes to |
|---|---|---|
| `BOX_CANARY` | `22` | boxes, gate, relay: the port of a process of the server |
| `BOX_SERVER` | `192.0.2.2` | boxes, gate: the server's address in the home subnet |
| `BOX_SERVER_ALL` | | gate: all addresses of the server, with commas, `BOX_SERVER` among them; empty: `BOX_SERVER` alone. The server's own only: another one keeps the gate at `starting` |
| `BOX_HOME_SUBNET` | `192.0.2.0/24` | gate. The same value as in the guard's file |
| `BOX_NEVER` | | gate, optional: addresses that are always closed. Left empty. When it is used, the guard's file has the same list |
| `BOX_PROBE_PUBLIC` | `203.0.113.10:443` | boxes: a public IPv4 address (a name fails) and port that answers; a box must not reach it directly |
| `BOX_PROBE_NAME` | `www.example` | boxes: a public name; a box must not resolve it |
| `BOX_WORK_MAX_GB` | `20` | boxes: the stated size of `/work` |
| `BOX_MEMORY` | `1024m` | boxes: the memory of each, swap included; empty: 768 MB, of which `/tmp` has 512 at most |
| `BOX_CPUS` | `3` | boxes: the processors each may use; empty: 1.5. Under load the server's other programs go first |
| `BOX_WORK_DIR`, `BOX_STORE_DIR` | `/srv/nousbox/work` | the two file systems. Empty: plain volumes, and the boxes stay closed |
| `BOX_RELAY_HOST`, `BOX_RELAY_KEY` | `code.example` | relay and boxes: the code host; relay: the only key in the boxes' containers. The key has 20 to 255 of `A-Z a-z 0-9 _ -`; empty or anything else: the relay forwards nothing (`not_configured`). With a good host it still sends a read of a repository that is not listed back to the host |
| `BOX_RELAY_API_HOST` | `api.github.com` | relay: the code host's REST API, for pull requests. Empty: every `/_relay/` call is refused (`api_off`); malformed: the relay forwards nothing |
| `BOX_RELAY_NO_MERGE` | `tfatykhov/nous` | relay: repositories, with commas, where no pull request is opened or merged, in any spelling, whatever the list says. Empty: compose sets `tfatykhov/nous` |

`BOX_RELAY_KEY` may refer to a value that stands **before** it in the same file: `BOX_RELAY_KEY=${GITHUB_TOKEN}`, without quotes or in double ones. In single quotes, or with the other value below it, it is not replaced.

`/etc/nous-sbx-guard.conf` (root, 0600): `HOME_SUBNET=`, and `BRIDGES=nous-rel0` for the relay. `NEVER=` is optional and left out.

## Host steps

Each with its check and its undo. The profile stays off until step 4. Nothing opens before the guard is there (step 6): until then the checks of the boxes, the gate and the relay do not pass.

**1. Two file systems of a fixed size**, for `/work` and for the keeper's store. They bound what the box can take of the server's disk, and take it at once: the images keep their blocks. Neither smaller than 1 GB; 256 MB of each stay free.

```bash
sudo install -d -m 0700 /srv/nousbox
sudo install -d -m 0755 /srv/nousbox/work /srv/nousbox/store                     # root's, and they stay root's
for v in work:20G store:30G; do f=/srv/nousbox/${v%:*}.img
  sudo test -e $f && continue      # an image that is there is never made again
  sudo install -m 0600 /dev/null $f && sudo fallocate -l ${v#*:} $f &&
    sudo mkfs.ext4 -q -m 0 -E nodiscard,lazy_itable_init=0,lazy_journal_init=0 $f
done
```

and two units, `/etc/systemd/system/srv-nousbox-work.mount` and, with `store` in each of the three places, `srv-nousbox-store.mount`. Units and not lines of `/etc/fstab`: the server's weekly `fstrim` goes by that file and would give the blocks back.

```ini
[Unit]
Description=The separate box: work
Before=docker.service
[Mount]
What=/srv/nousbox/work.img
Where=/srv/nousbox/work
Type=ext4
Options=loop,nosuid,nodev,nodiscard
[Install]
WantedBy=multi-user.target
```

then `sudo systemctl daemon-reload && sudo systemctl enable --now srv-nousbox-work.mount srv-nousbox-store.mount`.

- When there was no room, a file of 0 bytes is left: delete it before the next try.
- Check, and again after the first reboot: `findmnt /srv/nousbox/work && findmnt /srv/nousbox/store` prints each; `sudo sh -c 'ls -ldn /srv/nousbox/*/ /srv/nousbox/*/lost+found'` shows owner 0 for both and for `lost+found`; `sudo ls -ls /srv/nousbox` shows both images with mode 0600 and all their blocks (20 and 30 GB in the first column). `grep nousbox /etc/fstab` prints nothing.
- `fstrim -a`, run by hand, goes by what is mounted and gives the blocks back: `sudo fallocate -l 20G /srv/nousbox/work.img` takes them again, also while it is mounted.
- A folder that is not mounted keeps the boxes closed (`work`) and the keeper from starting. After mounting it: `docker restart nous-keeper nous-box1 nous-box2`.
- A work file system that was exchanged on purpose: the keeper says `work_replaced`, the boxes are closed (`keeper`). Stop the keeper, set `disk` to `null` in `/srv/nousbox/store/state.json`, start it: it remembers the new one.
- A keeper that says `state_damaged` with an empty store, while `/work` has goals' folders: put back the store, or remove the goals' folders from the work file system.
- Undo: stop boxes and keeper, `sudo systemctl disable --now` both units, delete them and the two image files, `sudo systemctl daemon-reload`.

**2. Compose and `.env`** (a backup of both first), with the next deploy of the application or at a quiet time: the application's container is made again, once, for the mounts, and that ends every run, coding job and task in it. Add the blocks of `docker-compose.yml`: `x-box-logging`, `x-box-small`, `x-box`, the eight mounts of `nous`, the five services, `networks`, `volumes`; and the values above, but for the relay's. `NOUS_BUILD_COMMIT` becomes a line of `.env` and is set nowhere else: build and start then use one commit.

- Check: `docker compose config --services` lists what it listed before, `docker compose --profile box config --services` the five names more, and `docker compose --profile box config nous-box1 nous-box2 | grep -E 'mem(swap)?_limit'` says one number in every line. `docker network ls | wc -l`: two internal networks and two others are made; `docker network create` fails when no address range is free. `docker compose up -d nous`: the application starts as before, with empty folders under `/run/nous-boxes*`.
- Undo: the boxes off first (step 4), `docker compose --profile box rm -f nous-box1 nous-box2 nous-gate nous-keeper nous-relay`, then restore the two backups and `docker compose up -d nous`. With the old file in place the five would be orphans, which `up --remove-orphans` removes. What stays, to be removed by name, each with the project's name in front: the volumes `nous-box1-sock`, `nous-box1-status`, `nous-box2-sock`, `nous-box2-status`, `nous-box-conf`, `nous-gate-status`, `nous-keeper-status`, `nous-relay-status` and the networks `box1-in`, `box2-in`, `box-out`, `relay-out`.
- A server that ran the profile of v1.5.0: before step 4, `docker rm -f nous-box nous-keeper` and remove its volumes `nous-box-sock` and `nous-box-status` by name. The volume `nous-keeper-status` stays: the keeper makes it root's, 0700, when it starts, and until then the boxes are closed (`keeper`).
- Container and bridge names are the server's: a second checkout on it cannot use the profile.

**3. Build.** A build without the profile does not build the boxes' images: name the profile.

```bash
grep ^NOUS_BUILD_COMMIT= .env      # the commit that is checked out
docker compose --profile box build nous-box1 nous-box2 nous-gate nous-keeper nous-relay
```

- Debian's packages are not pinned: now and then build with `--no-cache`, so that the boxes get their updates (the base images are by digest).
- Check: `docker images | grep nous-box` shows five names with the commit's tag.
- Undo: `docker image rm` by name.

**4. Start.** `docker compose --profile box up -d --no-build nous-box1 nous-box2 nous-gate nous-keeper` (with `--no-build` a missing image is an error, not a second build)

- Check: `docker inspect -f '{{.Config.Image}} {{.HostConfig.Memory}}' nous-box1 nous-box2 nous-gate nous-keeper` names the commit of step 3 and the limits. The keeper's `status.json` says `"ready": true`, and `docker exec nous-keeper ls -ldn /status-keeper` shows `drwx------` and owner 0. Both `box.json` say `"open": false`, the gate's `"ok": false`: the guard is not there yet. `docker inspect -f '{{.RestartCount}}'` stays 0.
- Undo, the boxes off: `docker compose --profile box stop nous-box1 nous-box2 nous-gate nous-keeper nous-relay`. Without the profile, `stop`, `up` and `down` leave running containers of the boxes alone, also `up` and `down` with `--remove-orphans`.

**5. The first half of the on-off check, before the guard is ever started.** What the guard has to stop must be open now; a row that is closed already proves nothing later.

```bash
docker exec -i nous-gate python - <<'E'
import os, socket, sys
sys.path.insert(0, "/srv"); import gate
host = gate.Host.parse(*(os.environ.get(k, "") for k in ("GATE_HOME", "GATE_SERVER", "GATE_CANARY", "GATE_NEVER")))
for name, (ip, port) in gate.check_targets(host).items():
    s = socket.socket(); s.settimeout(6)
    try: s.connect((ip, port)); print(name, "open")
    except TimeoutError: print(name, "timeout")
    except OSError as e: print(name, "answered", e.errno)
E
for n in 1 2; do docker exec -i nous-box$n python - <<'E'
import os, socket, sys
sys.path.insert(0, "/srv"); import server
for ip in server.gateways(): print("box to its gateway", server.connects(ip, int(os.environ["BOX_CANARY_PORT"])))
E
done
```

- Expected: `open` (or `answered 111`, which is an answer too) in every row: the outward gateway, both inner gateways, each address of the server, and both boxes. Also from `nous-gate`: a stand-in in a private network that answers, a home device and a public site. Keep the table.
- A row that says `timeout` already: another rule closes it. Find another canary port before going on.

**6. The guard.** Copy `scripts/ops/nous-sbx-guard` to `/usr/local/sbin/` (root, 0755) and the two services and the timer to `/etc/systemd/system/`, write `/etc/nous-sbx-guard.conf`.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nous-sbx-guard.service nous-sbx-guard-check.timer
```

- Check: `sudo nous-sbx-guard status` exits 0, prints a jump for `nous-sbx+` and one for `nous-gate0` and ends with "in force", the home subnet **that you wrote** and `never: 0`: a file that was refused is also "in force", with `home subnet: none`. Compare the subnets of the server's overlay networks and of docker bridges with names of their own with the home subnet: none may lie in it.
- After a change of the file: `sudo systemctl start nous-sbx-guard-check.service`; a file that is refused is said in its journal.
- Undo: `sudo systemctl disable --now nous-sbx-guard-check.timer nous-sbx-guard.service`, then `sudo nous-sbx-guard stop` (stopping the unit removes no rule), delete the five files (`/etc/nous-sbx-guard.conf` too), `daemon-reload`.

**7. The second half.** The commands of step 5 again: every row that was open says `timeout`, the private stand-in too; the home device and the public site are open. Within a minute `gate.json` says `"ok": true` with a check `timeout` for the outward gateway, each inner gateway and each address. Until the owner turns the sandbox on, `gate.json` says `"why": "off"` (`"settings"` before the application has written its settings, within a minute of the step 4) and both `box.json` `"open": false` with `"why": ["gate"]` and nothing else, and that is the state to expect. After that the boxes open by themselves, with or without a goal.

- Closed for another reason: `why` in `box.json` is `work`, `shm`, `keeper`, `canary`, `public`, `name` or `place`. A box that restarts again and again cannot write its `place.json`.

**8. Once on this server's kernel**, from the application's container, with two goal numbers that no goal has. It takes about twelve minutes: a goal keeps its box for two. It needs an application that writes the settings of the boxes, with the sandbox turned on (Sandbox tab) and no goal allowed to use it; within a minute both `box.json` say `"open": true`.

```bash
docker exec -i nous-agent python - <<'E'
import asyncio, time
from nous.box.client import BoxClient, BoxRefused
from nous.box.places import Places
ids = {"g9998": "00000000-0000-4000-8000-000000009998", "g9999": "00000000-0000-4000-8000-000000009999"}
one = Places([BoxClient("/run/nous-boxes/1/box.sock")])
async def run(goal, command, timeout=900):
    began = time.monotonic()
    while True:
        try:
            r = await (await one.held(goal, ids[goal])).run(command, task=1, timeout=timeout)
            return f"{time.monotonic() - began:.0f} s, exit {r.exit}", (r.out.head + r.err.head).strip()[-300:]
        except BoxRefused as e:
            if e.code != "busy": raise
            await asyncio.sleep(2)
async def main():
    other = None
    for goal in ("g9998", "g9999") * 3:
        left = "ls -A /tmp /dev/shm /dev/mqueue 2>/dev/null; ipcs -m | tail -n +4; ls -A /proc | grep -c ^[0-9]"
        print(goal, *await run(goal, left))
        mark = "echo x > /tmp/left; echo x > /dev/shm/left; ipcmk -M 4096 >/dev/null; umask 0; echo x > mine; chmod -R 777 ."
        print(goal, *await run(goal, mark))
        if other:
            print(goal, *await run(goal, f"cat /work/{other}/files/mine; ls /work /work/{other}; echo x >> /work/{other}/files/mine"))
        other = goal
    print(*await run("g9999", "curl -sS -m 20 -o /dev/null https://pypi.org"))
    print(*await run("g9999", "initdb -D db -c dynamic_shared_memory_type=mmap >/dev/null && echo database"))
    print(*await run("g9999", "python3 -m venv v && v/bin/pip --version >/dev/null && npm init -y >/dev/null && git init -q r && cc --version >/dev/null && echo tools"))
asyncio.run(main())
E
```

| What must hold | Where it shows |
|---|---|
| A box starts again and opens | the seconds of the first call of each turn: some 130 to 160; `docker inspect -f '{{.RestartCount}}' nous-box1` has grown by the changes |
| Nothing of the other goal is left | the first line of each turn names no file, no segment and only its own few processes |
| Files of another goal are refused, also when it opened them | the third line of each turn: `Permission denied` for each, exit not 0 |
| A goal that the application does not name has no way out | the `curl`: `403`, exit not 0 |
| The database and the tools work as a goal's user | `database`, `tools`. Installing packages shows with the first goal. With `free -m` before and after |
| The gate's and the relay's address on the other box's network take no connection, also from a socket that is bound to its device | below: `timeout`, `refused` or `unreachable`, never an answer |
| Listeners are bound to their device without any right | the gate's `gate.json` is `"ok": true` and a box's `why` has no `gate` while the sandbox is on |
| Both inner bridges are covered | steps 5 and 7 |

```bash
cat /proc/sys/net/bridge/bridge-nf-call-iptables   # for the notes
P=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' nous-gate)
for from in 1 2; do to=$((3 - from)); for who in gate:3128 relay:8080; do
  ip=$(docker inspect -f "{{with index .NetworkSettings.Networks \"${P}_box$to-in\"}}{{.IPAddress}}{{end}}" nous-${who%:*} 2>/dev/null) || continue
  docker exec -i -u 29999:29999 nous-box$from python - "$ip" ${who#*:} <<'E'
import socket, sys
for device in (False, True):
    s = socket.socket(); s.settimeout(6)
    try:
        if device: s.setsockopt(socket.SOL_SOCKET, 25, socket.if_nameindex()[1][1].encode() + b"\0")
        s.connect((sys.argv[1], int(sys.argv[2]))); print("ANSWERED")
    except OSError as e: print(type(e).__name__, e.errno)
E
done; done
```

- Undo: turn the sandbox off, `docker restart nous-box1`, then `sudo rm -rf /srv/nousbox/work/g9998 /srv/nousbox/work/g9999` and, with the keeper stopped, their folders under `/srv/nousbox/store/goals`.

**9. The relay**, when wanted, the guard first: `BRIDGES=nous-rel0` in its file, `sudo systemctl start nous-sbx-guard-check.service`, and `nous-sbx-guard status` shows three jumps. Then `BOX_RELAY_HOST` and `BOX_RELAY_KEY` in `.env`, the key typed by the owner or as a reference (see Host values). Then `docker compose --profile box up -d --no-build nous-relay nous-box1 nous-box2`: the boxes are made again, since their git asks the relay for everything at that host from then on. A read of a repository that is not listed is sent back to the host and goes through the gate. While the relay does not run, git of the boxes reaches that host not at all. LFS, and addresses with more than two parts, are answered `not_git`.

- Check: `relay.json` says `"ok": true`; `"why": "not_configured"` is a host or a key that is empty or malformed. A key that lost its end but still has the form shows only at the first read of a listed repository. The second command of step 8 again.
- Undo: `docker compose --profile box stop nous-relay`, empty both values, `docker compose --profile box up -d --no-build nous-box1 nous-box2`.

**A deploy** sets the new commit in `.env`, then builds and starts the boxes with the profile, after the application:

```bash
docker compose build && docker compose --profile box build nous-box1 nous-box2 nous-gate nous-keeper nous-relay
docker compose up -d && docker compose --profile box up -d --no-build nous-box1 nous-box2 nous-gate nous-keeper
```

Once the relay is on, its name is in the last line too. Without the second half of each line the boxes keep the images they have. A new image of a box ends the commands that run in it.

**A finished goal's files stay.** To remove them by hand: its box must not hold it (`place.json`), the keeper is stopped, then `sudo rm -rf /srv/nousbox/work/g12` and, for its snapshots too, `/srv/nousbox/store/goals/g12`; start the keeper again. Both folders, or neither. With only `/work/g12` removed the snapshots stay, and the box has no id left to refuse by: another goal with that number runs its commands, while the keeper refuses it (`other_goal`), so it has no snapshots and no restore.

## After a restart

| What | What happens |
|---|---|
| The application's container is made again | A running command is ended; the boxes stay open |
| A box ends or is killed | Every command in it is ended, the caller is told that the outcome is not known; open again when the checks have passed, and it holds no goal until one is asked for. A call of the goal it held waits, as for a box that starts |
| A box takes another goal | It ends by itself when the first one has not been in use for two minutes, and opens again in some 6 to 15 seconds; the caller waits |
| `nous-gate` | No network until its checks have passed; commands go on |
| `nous-keeper` | No snapshots and no answers meanwhile; commands go on for ten minutes, then the boxes are closed (`keeper`) until it reports again |
| `nous-relay` | No git for listed repositories until its checks have passed, and while it does not run none of that host at all |
| docker, the server | All of them, closed until checked; the guard and the two file systems come before docker |

## Pull requests

On a goal's page each repository has **May merge**. Where it is on, the goal's commands may open a pull request of a `nous-box/<goal>/` branch of that goal to the repository's default branch and squash-merge it, with no person's step. Turning it on asks to be confirmed. Nous's own repository (`NOUS_GITHUB_DEFAULT_REPO`, and `tfatykhov/nous`) is refused in any spelling. A new goal starts without it.

The relay takes three calls, two POST with a JSON body of at most 8 KB sent with `Content-Length` and a GET with no body; anything else under `/_relay/` is refused:

- `/_relay/<owner>/<name>/pulls`, `{"head": "nous-box/<goal>/...", "title": "...", "body": "..."}`: 201 `{"number", "head_sha", "base", "state"}`.
- `/_relay/<owner>/<name>/pulls/<number>/merge`, `{"sha": "<head_sha>"}`: 200 `{"merged": true, "sha"}`. Only when the branch is under `nous-box/<goal>/` of the box's goal in the same repository (`pr_head`, `pr_fork`), its base is the default branch (`pr_base`), it is open (`pr_closed`), its head is that sha (`merge_sha`, with the head now) and the code host says `clean`, that is its checks and reviews allow it (`merge_not_ready`, with the host's word). The merge itself names that sha, so a head that moved meanwhile is refused by the host.
- GET `/_relay/<owner>/<name>/pulls/<number>/checks`: 200 `{"head_sha", "mergeable_state", "checks": [{"name", "status", "conclusion"}]}`, at most 50 checks: the head's check runs, then its commit statuses while there is room. The pull request passes the same checks of branch, repository and base as a merge, open or not. A name is the host's text, clipped to 100 printable ASCII characters; no log, link or other field is passed on. A fix of a failing check is pushed to the same branch, and the pull request takes it.

A refusal names its code in `X-Relay`. When the host declines (`host_declined`), `outside_text` holds its own words, clipped; `host_rate_limited` is its rate limit. `goal_rate_limited` (429) is the relay's own: in a rolling hour a goal opens at most 10 pull requests, merges at most 10 and reads checks at most 120 times; the counts live in the relay's memory and start again when it restarts. `relay.log` has one line per call: `op` `pr_open`, `pr_merge` or `pr_checks`, `pr`, `sha`.

The owner's part:

- The relay's key decides what a merge can do. Give its account the **Write** role, not Admin, on the repositories it may merge in, so that the branch rules bind it too; it needs to write contents and pull requests. A merge to a main branch without rules is live at once wherever that branch is published or deployed from.
- The key must not carry the code host's `workflow` scope (on GitHub; a classic token with `repo` alone is enough), so that no box can change `.github/workflows`. Check it whenever the key is replaced.
- A repository on a goal's merge list runs whatever the workflows of its default branch do, with code a box wrote, as soon as it is merged. List only repositories where that is acceptable.
- `RELAY_NO_MERGE` is a backstop that holds even when a list says otherwise. Set empty in the relay's environment, it keeps no repository out; compose sets `tfatykhov/nous` when `BOX_RELAY_NO_MERGE` is empty. A value there replaces it, so list `tfatykhov/nous` in it too.
- Deploy: migration 144, then the relay's image (it reads list versions 2 and 3), then the application. The application writes version 3 only once a goal may merge, and a relay that reads only version 2 then forwards nothing. Rollback: turn **May merge** off on every goal, or roll the application back, before the relay.

## Repositories a team makes

A team may make up to 3 private repositories for its goal, under the relay key's account, with names it chooses: lowercase letters, digits and hyphens, 1 to 40, with no prefix. The Team tab's **Let teams make repositories** (`team_repositories_mode`, on by default, live) says whether it may; a goal's own switch on its page, **Its team may make repositories**, says otherwise for that goal (as the Team tab, yes or no; yes asks to be confirmed, and so does as the Team tab, also when the sandbox is turned on, while the Team tab says yes and its team could not make repositories before). A goal made from Telegram follows the Team tab, with no visit to its page.

- The coordinator sends `goal_plan(new_repository="name")` alone. The application reserves `<login>/<name>`: it adds it to the goal's repositories, its merge list and `sandbox_made` (migration 148, at most 3, a name stays there when the owner removes it from the lists). A goal that uses the sandbox by standing access keeps it so: while standing access lasts it is served the repositories its team made that are still listed, with the home network closed, and once standing access is off it is served nothing; the reservation grants nothing the owner did not confirm. Each rule is asked again under the goal's lock: an open team session, the goal may use the sandbox, the switch, the count, the full list, Nous's own repository, and no goal's list holding the name in any spelling.
- The relay makes it at the first git or pull request call of a box of that goal: only when the name is in that goal's `made` list, under the key's own account (`made_account`), not in `made.json` for another goal (`made_taken`), and the code host answers 404 for it. An existing repository is never taken over, private or public, also one of the same account: it is refused (`made_taken`) unless `made.json` says the relay made it for this goal. It is made private, with a README so that it has a default branch (the account's default name) and the description `nous made <nonce>`; an answer that is not private, names another repository or another owner than the key's account is refused (`host_answer`), and the name stays pending. Until the relay has read its account it answers `starting`. In a rolling hour a goal tries to make at most 3, each try counted with its existence check (`goal_rate_limited`); `relay.log` has the line `op` `repo_new`.
- Nothing is ever deleted, renamed or changed in its settings: the relay has no such call.
- A made repository has no workflows (the key has no `workflow` scope), so its merge is `clean` at once: the team's checking member is its only check. The build pattern a coordinator is told: a member builds and opens the pull request without merging, a second one runs the tests, reads the checks, merges, then pulls the default branch and keeps each file to deploy with `box_keep` (one regular file a call, at most 20 a task, each renamed `kept-<n>-<name>` in its `out/` folder) and a short manifest naming the path each kept file has in the site or app; the deploy task waits on both, takes that `out/` folder in `artifacts` and puts each file where the manifest says. A whole tree is not kept: a site of more than 19 files needs more than one keeping task.

The owner's part: the relay key stays a classic token with `repo` alone (no `workflow`, no `delete_repo`), of the agent's machine user.

Deploy: migration 148, then the relay's image (it reads list versions 2 to 4), then the application. The application writes version 4 once a goal has a made repository still listed, and a relay that reads only up to version 3 then forwards nothing. The application names every made repository that is still on a goal's list in `made`, whatever the switches say: turning **Let teams make repositories** or a goal's switch off stops new reservations only.

Rollback, in this order. An older application writes no `made` list, and the relay then forwards a listed name to whatever repository has it, also one it refused as existing (`made_taken`), so the made names must leave the lists first:

1. Turn **Let teams make repositories** off and each goal's own switch to no, so that no new name is reserved:

   ```sql
   UPDATE brain.goals SET sandbox_make = FALSE WHERE sandbox_make IS DISTINCT FROM FALSE;
   ```

2. Take every made name off the goals' repository and merge lists (`sandbox_made` keeps them):

   ```sql
   UPDATE brain.goals AS g SET
       sandbox_repositories = COALESCE((
           SELECT jsonb_agg(r.item ORDER BY r.n)
           FROM jsonb_array_elements_text(g.sandbox_repositories) WITH ORDINALITY AS r(item, n)
           WHERE lower(r.item) NOT IN (SELECT lower(m) FROM jsonb_array_elements_text(g.sandbox_made) AS m)
       ), '[]'::jsonb),
       sandbox_merge = COALESCE((
           SELECT jsonb_agg(r.item ORDER BY r.n)
           FROM jsonb_array_elements_text(g.sandbox_merge) WITH ORDINALITY AS r(item, n)
           WHERE lower(r.item) NOT IN (SELECT lower(m) FROM jsonb_array_elements_text(g.sandbox_made) AS m)
       ), '[]'::jsonb)
   WHERE g.sandbox_made <> '[]'::jsonb;
   ```

3. Roll back the application, then the relay.
4. Drop `sandbox_make` and `sandbox_made` (the check goes with them) and delete version 148 from `schema_migrations`.

The made repositories stay with the code host, private, and `made.json` stays on the status volume.

### Relay refusal codes

Every refusal of the relay names one of these in its `X-Relay` header (the list in `box/relay.py`'s docstring):

| Code | Why |
|------|-----|
| `not_configured` | A host value is empty or malformed |
| `starting` | Its first checks have not passed yet, or it has not read its account for a made repository |
| `checks` | Its last round of checks failed or is older than ten minutes |
| `list` | `relay.json` is missing, broken or older than ten minutes |
| `busy` | 32 connections are open, or 16 of one box |
| `bad_request` | A request head or body it does not take (two lengths, an encoding other than gzip, a body on a GET) |
| `not_git` | Not one of the git calls or `/_relay/` calls above (also LFS, and addresses with more than two parts) |
| `not_listed` | The repository is not on the goal's list |
| `no_place` | The box or its goal is not certain |
| `no_goal` | The goal is not in `relay.json` |
| `too_large` | A body over its limit (200 MB for git, 8 KB for `/_relay/`) |
| `push_encoded` | A push with a `Content-Encoding` |
| `push_list` | A push's list of changes it cannot read |
| `push_capability` | A push capability or object format it does not take |
| `push_branch` | A branch not under `nous-box/`, or under another goal's prefix |
| `push_delete` | A push that deletes a branch |
| `push_update` | A push that changes a branch that is not under the box's own `nous-box/<goal>/` |
| `no_name` | The code host's name does not resolve |
| `private` | The code host's name resolves to an address that is not public |
| `connect` | No connection to the code host |
| `tls` | The TLS handshake with the code host failed |
| `host_refused` | The host answered 401 or 403 |
| `not_found` | The host answered 404 |
| `moved` | The host answered a redirect |
| `host_answer` | The host's answer is not what was asked (a made repository that is not private or has another name) |
| `api_off` | `BOX_RELAY_API_HOST` is empty |
| `bad_json` | A `/_relay/` body that is not the JSON asked for |
| `pr_head`, `pr_fork`, `pr_base`, `pr_closed` | A pull request whose branch, repository, base or state does not allow the call (see Pull requests) |
| `merge_not_listed` | The repository is not on the goal's merge list |
| `merge_never` | The repository is in `RELAY_NO_MERGE` |
| `merge_sha`, `merge_not_ready` | The head is not that sha, or the host does not say `clean` (JSON with the detail) |
| `host_declined` | The host declined a merge or a new pull request (`outside_text` holds its words) |
| `host_rate_limited` | The host's rate limit |
| `made_account` | A made name not under the key's own account |
| `made_taken` | A made name that exists and the relay did not make for this goal |
| `made_record` | `made.json` cannot be read |
| `goal_rate_limited` | 429: in a rolling hour the goal opened 10 pull requests, merged 10, read checks 120 times or tried to make 3 repositories |

## Relay HTTP operations

In **Integrations ? Sandbox services**, choose a CLI relay, its HTTPS origin, and the key and base URL variable names expected by the CLI. Under **Provider access**, select **Selected HTTP methods on any path** and enter methods such as `GET, POST, PATCH`, or choose **All HTTP methods on any path**. The caller supplies the path and query at request time. All methods includes operations that change or delete provider resources. The relay handles ordinary HTTP requests and excludes tunneling and diagnostic echo methods (CONNECT, TRACE and TRACK).

Existing relays keep their exact POST targets and optional GET setting until the owner changes them. After changing permissions, give the member a fresh relay assignment. Rebuild the app and both box images to enable method-based relays. There are no additional environment variables.

For example, with a relay configured for `RENDER_BASE_URL`, `RENDER_API_KEY` and the Authorization header, a sandbox command can run `curl -X PATCH "$RENDER_BASE_URL/v1/renders/intro" -H "Authorization: Bearer $RENDER_API_KEY" -H "Content-Type: application/json" --data '{"title":"Intro"}'`. The local token is per command. Nous supplies the real credential on the host.

## Resuming provider jobs

A relay can track an asynchronous provider job across member runs. In **Sandbox services**, edit the CLI relay, allow GET for polling, and select **Allow resumable jobs on this relay**. Configure the response field containing the operation ID and a polling path with one `{id}` component. A relay using exact POST targets also needs its fixed launch path. Configure the completion field and value, the error field, and the result field from the provider's JSON responses. Dotted field paths can include array indexes.

Assign the relay to a member with `box_run`. With method-based permissions, the member POSTs a JSON envelope such as `{"method":"PATCH","path":"/v1/renders/intro","body":{"title":"Intro"}}` to `/_nous/jobs/render` on the assigned local relay base URL. The provider method must be granted. Omit the body for a bodyless launch. With exact POST targets, send the original provider JSON instead. Choose a stable slot name for each intended operation. Only launches sent through the local jobs endpoint receive a resumable handle and use the eight-slot goal budget. Direct calls use the per-run relay budget. Repeating the same slot and inputs returns the original handle. An `unknown` submission may already have reached the provider. Reuse its slot when checking its state to avoid submitting it again.

The creating member can GET `/_nous/jobs/<handle>`. A coordinator can also read the handle from `team_status` and use `task_assign` to give another member the same relay and `job_handle`. Respect the returned `retry_after` in seconds. A goal can use eight job slots and 128 provider polls in total. A job expires after 24 hours or at the goal deadline, whichever comes first. A completed job returns up to 64 KiB from the configured result field. Use a provider's download endpoint for the media itself, then keep the file with `box_keep`.

## Keeping a task's outputs

A member with `box_keep` can copy files throughout the three minutes reserved for its report. On the first model request with ten minutes or less remaining, the harness reminds the member to finish its outputs.

Rebuild the Nous app and both box images to use the 50 MiB kept-output ceiling. Telegram delivery streams the verified file through private temporary storage.

For automatic recovery, place files in the try's own folder `t<n>/out/<key>/` inside the sandbox, which the sandbox prompt names. Write their filenames, one per line, into `t<n>/out/<key>.list`, which the start of the run creates empty. A list that cannot be read at the end (the box answers so also when it was removed), a named file that was not kept, or a start that could not create the list leaves the try partial: its files stay kept, but no member is shown them as a finished set. Each name may contain up to 80 ASCII letters, digits, underscores, periods or hyphens and must start with a letter, digit or underscore. The key is new at each start of a run, so a session that reuses a task number, a rerun after a restart and a task the coordinator gives again never collect what an earlier run left there: a file of an earlier run is kept only when the member copies it in. The harness reads the list when the run ends, including on timeout. It uses the same access checks, regular-file restrictions and shared limits as manual keeps (50 MiB per file, 20 files and 50 MiB total for each try: the task's workspace `out/` folder keeps the files of all its tries; a file an earlier try kept with the same name and bytes is not written again, but counts toward this try's limits). The coordinator finds the kept files in the task's workspace `out/` folder.

## A sandbox member's tools

`set:box` gives a member `box_run`, `box_keep`, `cache_retrieve`, `web_search`, `web_fetch`, `read_goal_file` and `write_file`. Saved sets keep what the owner saved: a saved `box` set gains the two new tools only when the owner edits it. Shell commands run only in the sandbox, through `box_run`. `write_file` of a member with a tool of the sandbox writes only its notes, under `intentions/<root>/tasks/<n>/notes/` of the workspace, at most 2 MB and 100 files together; never `out/` or `inputs/`. Its notes are data for whoever reads them later, not instructions. `read_goal_file` reads a text file of the member's own task folder or of the folder of another task of the goal, of this session or an earlier one, that goes online and reads nothing private, never a private task's or a connected service member's. A relay or a credentialed service is given beside member tools that read nothing private, never `browser_task`. One rule holds for every list: no list both reads private things (`read_file`, `recall_deep`, memory) and reaches outside (the web, the sandbox, a relay, a credentialed service).
