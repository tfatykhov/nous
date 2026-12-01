# The separate box (F125)

A container beside Nous in which a goal's team can run shell commands. It is off: its four services run only with the compose profile `box`, the owner's switch is on the Sandbox tab of Limits and tools, and the box, the gate and the relay refuse everything while a host value that they need is empty.

## The parts

| Service | Program | What it does |
|---|---|---|
| `nous-box` | `box/server.py` | Runs one command per request as user 2000 in `/work`, and ends everything below it. Takes requests on a unix socket that only root may open; the application's side is `nous/box/` |
| `nous-gate` | `box/gate.py` | The web proxy of the box, its only way to a network. Looks names up itself and connects to the address it checked. Never the server itself, docker's networks, private networks other than the home subnet, link-local addresses or the never list; the home subnet when the owner's setting says open |
| `nous-keeper` | `box/keeper.py` | Snapshots of `/work` into its store, and restore into a new folder. No network |
| `nous-relay` | `box/relay.py` | git over http for the listed repositories of one code host. It holds the key; a push may only create branches under `nous-box/` |
| host | `scripts/ops/nous-sbx-guard` | Firewall rules for the three bridges, put in force before docker and again each minute |

The images (`box/Dockerfile`) are built from the folder `box/` alone and hold neither Nous nor its data. `nous-box` has the tools a command may use, the other three are one small image under three names. They are tagged with `NOUS_BUILD_COMMIT` and are never pulled from a registry. The services are ordinary compose services, never swarm services.

Everything starts closed and opens when its own checks have passed. A check passes only on a timeout: the canary port, a port of a process of the server itself, must not answer.

## Networks and volumes

| Network | Bridge | Who |
|---|---|---|
| `box-in` (internal) | `nous-sbx0` | box, gate (alias `gate`), relay (alias `relay`) |
| `box-out` | `nous-gate0` | gate |
| `relay-out` | `nous-rel0` | relay |

The guard knows the networks by these bridge names. Subnets and gateways are docker's own: the checks ask the first address of each network.

| Volume | Written by | Read by |
|---|---|---|
| `nous-box-sock` | box `/run/nous-box` | application |
| `nous-box-conf` | application `/run/nous-box-conf` | gate, keeper, relay `/conf` |
| `nous-box-status` | box `/status` | keeper `/box-status`, application `/run/nous-box-status/box` |
| `nous-gate-status` | gate `/status-gate` | application `.../gate` |
| `nous-keeper-status` | keeper `/status-keeper` | box `/keeper`, application `.../keeper` |
| `nous-relay-status` | relay `/status-relay` | application `.../relay` |
| `BOX_WORK_DIR` | box and keeper `/work` | |
| `BOX_STORE_DIR` | keeper `/store` | |

Every reader mounts with `nocopy`, so that a new volume gets its owner from the image of its writer, whichever container is made last. The application mounts all but its settings folder read-only; while the profile is off the volumes are empty.

## Files

The formats are in the first lines of each program.

| File | Written by | What it says |
|---|---|---|
| `/conf/gate.json` | application | on, home open, block list, bytes out per hour. Older than ten minutes, missing or broken: the home subnet is closed |
| `/conf/relay.json` | application | the repositories. Older than ten minutes, missing or broken: the relay forwards nothing |
| `/conf/keeper/<id>.json` | application | one request each: pick the goal, take a snapshot, restore |
| `box.json`, `activity.json` | box | open and why not, the goal, commands; for the keeper: when commands ran |
| `gate.json`, `gate.log` | gate | the last round of checks, `home` (`open`, `closed_by_owner`, `closed_by_check`, `closed_by_settings`, `closed_by_host`, `closed`) and since when; one line per connection |
| `goal.json`, `status.json` | keeper | whose files `/work` holds; snapshots, answers, problem |
| `relay.json`, `relay.log` | relay | the last round of checks, the state of the list; one line per request |

A status file stays after its container was stopped: a reader looks at its time first. The words for the settings and the list can be a minute old. The box's answer to `health` is the state of the box's checks; a command may still be refused.

## Host values

In the host's `.env`; none has an address as default. Empty: the program that needs it refuses everything; `BOX_NEVER` and `BOX_SERVER_ALL` may be empty. The memory of the box, swap included, is fixed in the compose file (1536 MB), as are the other limits.

| Value | Example | Goes to |
|---|---|---|
| `BOX_CANARY` | `22` | box, gate, relay: the port of a process of the server |
| `BOX_SERVER` | `192.0.2.2` | box, gate: the server's address in the home subnet |
| `BOX_SERVER_ALL` | | gate: all addresses of the server, with commas, `BOX_SERVER` among them; empty: `BOX_SERVER` alone. The server's own only: another one keeps the gate at `starting` |
| `BOX_HOME_SUBNET` | `192.0.2.0/24` | gate. The same value as in the guard's file |
| `BOX_NEVER` | | gate, optional: addresses that are always closed. Left empty. When it is used, the guard's file has the same list |
| `BOX_PROBE_PUBLIC` | `203.0.113.10:443` | box: a public IPv4 address (a name fails) and port that answers; the box must not reach it directly |
| `BOX_PROBE_NAME` | `www.example` | box: a public name; the box must not resolve it |
| `BOX_WORK_MAX_GB` | `10` | box: the stated size of `/work` |
| `BOX_WORK_DIR`, `BOX_STORE_DIR` | `/srv/nousbox/work` | the two file systems. Empty: plain volumes, and the box stays closed |
| `BOX_RELAY_HOST`, `BOX_RELAY_KEY` | `code.example` | relay and box: the code host; relay: the only key in the box's containers. The key has 20 to 255 of `A-Z a-z 0-9 _ -`; empty or anything else: the relay forwards nothing (`not_configured`). With a good host it still sends a read of a repository that is not listed back to the host |

`/etc/nous-sbx-guard.conf` (root, 0600): `HOME_SUBNET=`, and `BRIDGES=nous-rel0` for the relay. `NEVER=` is optional and left out.

## Host steps

Each with its check and its undo. The profile stays off until step 5.

**1. Two file systems of a fixed size**, for `/work` and for the keeper's store. They bound what the box can take of the server's disk, and take it at once: the images keep their blocks. Neither smaller than 1 GB; 256 MB of each stay free.

```bash
sudo install -d -m 0700 /srv/nousbox
sudo install -d -m 0755 /srv/nousbox/work /srv/nousbox/store                     # root's, and they stay root's
for v in work:10G store:20G; do f=/srv/nousbox/${v%:*}.img
  sudo test -e $f && continue      # an image that is there is never made again
  sudo install -m 0600 /dev/null $f && sudo fallocate -l ${v#*:} $f &&
    sudo mkfs.ext4 -q -m 0 -E nodiscard,lazy_itable_init=0,lazy_journal_init=0,root_owner=2000:2000 $f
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
- Check, and again after the first reboot: `findmnt /srv/nousbox/work && findmnt /srv/nousbox/store` prints each; `sudo sh -c 'ls -ldn /srv/nousbox/*/ /srv/nousbox/*/lost+found'` shows owner 2000 for both and 0 for `lost+found`; `sudo ls -ls /srv/nousbox` shows both images with mode 0600 and all their blocks (10 and 20 GB in the first column). `grep nousbox /etc/fstab` prints nothing.
- `fstrim -a`, run by hand, goes by what is mounted and gives the blocks back: `sudo fallocate -l 10G /srv/nousbox/work.img` takes them again, also while it is mounted.
- A folder that is not mounted keeps the box closed (`work`) and the keeper from starting. After mounting it: `docker restart nous-keeper nous-box`.
- After any change of the two mounts the keeper's `goal.json` still names the goal. If it says none although one was picked, the wrong store is mounted.
- After the store was replaced on purpose: `docker exec nous-agent rm /run/nous-box-conf/picked.json`, the application's note of the first goal. Without that the Sandbox tab goes on saying that the wrong store is mounted.
- Undo: stop box and keeper, `sudo systemctl disable --now` both units, delete them and the two image files, `sudo systemctl daemon-reload`.

**2. The guard.** Copy `scripts/ops/nous-sbx-guard` to `/usr/local/sbin/` (root, 0755) and the two services and the timer to `/etc/systemd/system/`, write `/etc/nous-sbx-guard.conf`.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nous-sbx-guard.service nous-sbx-guard-check.timer
```

- Check: `sudo nous-sbx-guard status` exits 0, prints one jump per bridge and ends with "in force", the home subnet **that you wrote** and `never: 0`: a file that was refused is also "in force", with `home subnet: none`. The bridges need not exist yet. Compare the subnets of the server's overlay networks and of docker bridges with names of their own with the home subnet: none may lie in it.
- After a change of the file: `sudo systemctl start nous-sbx-guard-check.service`; a file that is refused is said in its journal.
- Undo: `sudo systemctl disable --now nous-sbx-guard-check.timer nous-sbx-guard.service`, then `sudo nous-sbx-guard stop` (stopping the unit removes no rule), delete the five files (`/etc/nous-sbx-guard.conf` too), `daemon-reload`.

**3. Compose and `.env`** (a backup of both first), with the next deploy of the application or at a quiet time: the application's container is made again, once, for the mounts, and that ends every run, coding job and task in it. Add the blocks of `docker-compose.yml`: `x-box-logging`, `x-box-small`, the six mounts of `nous`, the four services, `networks`, `volumes`; and the values above, but for the relay's. `NOUS_BUILD_COMMIT` becomes a line of `.env` and is set nowhere else: build and start then use one commit.

- Check: `docker compose config --services` lists what it listed before, `docker compose --profile box config --services` the four names more, and `docker compose --profile box config nous-box | grep -E 'mem(swap)?_limit'` says 1610612736 twice. `docker compose up -d nous`: the application starts as before, with empty folders under `/run/nous-box*`.
- Undo: the box off first (step 5), `docker compose --profile box rm -f nous-box nous-gate nous-keeper nous-relay`, then restore the two backups and `docker compose up -d nous`. With the old file in place the four would be orphans, which `up --remove-orphans` removes. What stays, to be removed by name: the volumes `nous-box-sock`, `nous-box-conf`, `nous-box-status`, `nous-gate-status`, `nous-keeper-status`, `nous-relay-status` and the networks `box-in`, `box-out`, `relay-out`, each with the project's name in front.
- Container and bridge names are the server's: a second checkout on it cannot use the profile.

**4. Build.** A build without the profile does not build the box's images: name the profile.

```bash
grep ^NOUS_BUILD_COMMIT= .env      # the commit that is checked out
docker compose --profile box build nous-box nous-gate nous-keeper nous-relay
```

- Debian's packages are not pinned: now and then build with `--no-cache`, so that the box gets their updates (the base images are by digest).
- Check: `docker images | grep nous-box` shows four names with the commit's tag.
- Undo: `docker image rm` by name.

**5. Start.** `docker compose --profile box up -d --no-build nous-box nous-gate nous-keeper` (with `--no-build` a missing image is an error, not a second build)

- Check: `docker inspect -f '{{.Config.Image}} {{.HostConfig.Memory}}' nous-box nous-gate nous-keeper` names the commit of step 4 and 1610612736, 134217728, 201326592. Within a minute `gate.json` says `"ok": true` with three checks `timeout`, and the keeper's `status.json` `"problem": null`. The application writes the settings files within a minute of the first status of a program. Until the owner turns the sandbox on and picks a goal, `gate.json` says `"why": "off"`, `box.json` `"open": false` with `"why": ["gate"]` and nothing else, and that is the state to expect. After that the box opens by itself, and the keeper gives the folder to the goal.
- Closed for another reason: `why` in `box.json` is `work`, `shm`, `goal`, `canary`, `public`, `name` or `activity`.
- A command is refused (`wrong_goal`) until a goal was picked. Its files belong to that goal for good.
- Undo, the box off: `docker compose --profile box stop nous-box nous-gate nous-keeper nous-relay`. Without the profile, `stop`, `up` and `down` leave running containers of the box alone, also `up` and `down` with `--remove-orphans`.

**6. On-off check**, once. Stop the timer first. From `nous-gate`, connect to the canary port at its gateways and at the server's addresses, and to a stand-in in a private network that answers. With the guard on all of these time out, and the home device and a public site are open. Repeat it after `nous-sbx-guard stop`, then `start`, and the timer again: the two tables must differ in every row that timed out, otherwise the probe proves nothing and another canary is needed. Keep them with the deploy notes.

**7. The relay**, when wanted, the guard first: `BRIDGES=nous-rel0` in its file, `sudo systemctl start nous-sbx-guard-check.service`, and `nous-sbx-guard status` shows three jumps. Then `BOX_RELAY_HOST` and `BOX_RELAY_KEY` in `.env`, the key typed by the owner and in single quotes (`BOX_RELAY_KEY='...'`): compose replaces a `$` outside them. Then `docker compose --profile box up -d --no-build nous-relay nous-box`: the box is made again, since its git asks the relay for everything at that host from then on. A read of a repository that is not listed is sent back to the host and goes through the gate. While the relay does not run, git of the box reaches that host not at all. LFS, and addresses with more than two parts, are answered `not_git`.

- Check: `relay.json` says `"ok": true`; `"why": "not_configured"` is a host or a key that is empty or malformed. A key that lost its end but still has the form shows only at the first read of a listed repository.
- Undo: `docker compose --profile box stop nous-relay`, empty both values, `docker compose --profile box up -d --no-build nous-box`.

**A deploy** sets the new commit in `.env`, then builds and starts the box with the profile, after the application:

```bash
docker compose build && docker compose --profile box build nous-box nous-gate nous-keeper nous-relay
docker compose up -d && docker compose --profile box up -d --no-build nous-box nous-gate nous-keeper
```

Once the relay is on, its name is in the last line too. Without the second half of each line the box keeps the images it has. A new image of the box ends the command that runs in it.

## After a restart

| What | What happens |
|---|---|
| The application's container is made again | A running command is ended; the box stays open |
| `nous-box` ends or is killed | Every command is ended, the caller is told that the outcome is not known; open again when the checks have passed |
| `nous-gate` | No network until its checks have passed; commands go on |
| `nous-keeper` | No snapshots and no answers meanwhile; commands go on |
| `nous-relay` | No git for listed repositories until its checks have passed, and while it does not run none of that host at all |
| docker, the server | All of them, closed until checked; the guard and the two file systems come before docker |
