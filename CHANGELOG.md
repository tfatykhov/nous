# Changelog

All notable changes to Nous. Release notes for each version also live on the [GitHub releases page](https://github.com/tfatykhov/nous/releases).

## Unreleased

- Existing model profiles now apply saved default and group choices to chat and tasks on the first start after upgrading.
- Choose a default effort and one per job on Models. The change applies from the next turn, without a restart.
- A small mistake in a tool call no longer ends a task on ChatGPT, Gemini or a home model. Nous repairs it or tells the model what to correct, as with Claude.
- The usual effort is now Medium instead of High. Set `NOUS_EFFORT=high` or choose High on Models to keep the old level.

# v1.7.0 — Chat on the Web and Android

**768 commits, 137 pull requests, 833 files changed since v1.6.0** (December 17 → December 25, 2026)

Start a conversation on the web, continue on your phone and pick it up in your private Telegram chat. While Nous works, you can follow each step, then find reports and files in Updates. Chat is off by default, and you choose which paired phones can use it.

---

## Highlights

- **One conversation across devices.** Replies appear as Nous writes them. Stop a reply or start a new chat from the companion.
- **Updates.** Read a report, open the files that came with it and ask Nous a question about the result.
- **Earlier and Search.** Choose a day or find a phrase and open the conversation at the matching message.
- **Android companion.** Signed beta releases bring chat, cards, file previews and reply alerts to phones and tablets.
- **Read aloud and Next steps.** Listen to a reply with a voice on your device or an optional Deepgram voice, or choose one of the follow-ups Nous offers.
- **Team reviews.** Reviewers check the owner's attachments and the changes to the code. Minor notes can accompany a pass.
- **Commitments.** See whether Nous is ready to follow up, what it has done today and what is waiting for you.
- **Internet access by goal.** Give a sandbox access to selected sites or turn off its internet connection.

---

## Companion Chat (F127)

### One conversation *(off by default)*
- Turn on chat under **Settings → Heartbeat, alerts and companion → Companion app**. For each phone, also allow **Chat with Nous** under **Integrations → Devices**. Pairing or pairing again leaves that permission off. Web chat needs owner or login proxy authentication.
- **New chat** starts a conversation for the companion and Telegram together. Messages sent in Telegram while the switch is off stay separate. Turning chat off hides the conversation and Updates. A reply already in progress can finish.
- Chat features below come with the switch. **Details** shows the steps behind a reply, time spent, which service was used and why a step failed. When available, pictures show what Nous sees in a browser or on a computer.
- Read tables, charts and code in the reply. Answer a short question or form in place. Copy a reply or choose **Read aloud** to use a voice on the device. The web reader needs an installed English voice. On Android, use the app.
- **A natural voice** is optional. Save a Deepgram key under **Settings → Heartbeat, alerts and companion → Companion app** and pick one of four English voices. With it you can start listening while Nous is still writing. The text being read is sent to Deepgram, with its use for model improvement turned off in each request. The key stays on the server, encrypted with the host's key file. A daily limit (10,000 characters by default) caps the cost. If Deepgram cannot answer, the voice on the device takes over. The Android app gains this in its next beta.
- The latest finished reply can offer up to two **Next steps**. Choosing one sends its words once, even if the same reply is open on another device. Your draft stays in the message field.
- **Earlier** opens read-only conversations by local date. **Search** finds words in current and earlier messages, including table cells, file names and captions. It ignores case, keeps accents distinct and opens the match in context. It does not search the contents of attached files.

### Files and Updates
- **Attachments** are enabled by default. Add images, PDFs, text or code to a message. A failed upload leaves the draft and its other files in place. Open returned documents, preview pictures and videos, and play audio in the conversation. Previews come from Nous. Your device contacts an outside player or site only when you choose to open the item.
- **Updates** comes with chat. Filter reports, warnings and results by Checks, Tasks or Goals. Read status follows you across devices. **Mark all as read** leaves newer arrivals unread. Ask about a report to bring it into the conversation.
- **Background files** also need `NOUS_INTENTIONS_ENABLED` (off by default). When Nous can trace the work to the owner, it keeps a copy after Telegram accepts the file. A task or workflow normally lists its files with its result. Work without a report gets one entry for the run. If an expected result never arrives, the files appear about an hour after the run ends.
- Older schedules qualify when their recorded origin and destination are the owner's same private Telegram chat. A failed copy does not affect delivery to Telegram.
- **Send updates to Telegram too** is on by default. Turning it off suppresses Telegram copies of reports and results saved in Updates. Warnings still go to Telegram. Questions and approvals keep their usual delivery.

---

## Android Companion (F097)

- **19 signed prereleases** from `0.1.86-beta` through [`0.1.241-beta`](https://github.com/tfatykhov/nous/releases/tag/0.1.241-beta). The Android app has its own version numbers. To follow it in Obtainium, include prereleases and filter titles with `^Android `.
- On larger screens the app can show chat beside a card. Drag the divider to give one more space. The app follows the device's appearance by default. Choose Light or Dark in Settings. The web companion also remembers its own appearance choice. Cards show when a request is in progress, and you can open reply details without losing your place.
- **Save** opens Android's file picker. Pick a destination, follow the download and open the saved copy with an app on the device.
- Push is enabled by default and needs server configuration. With chat and notifications allowed, the phone that asked for a reply can alert you when it finishes. The push contains no reply text. Reports are silent, while warnings and results can sound an alert.
- **New in 0.1.241-beta ([#1230](https://github.com/tfatykhov/nous/pull/1230)).** Back from Settings returns to the card, message or update you were reading. **Earlier** loads the next page as you scroll. If loading fails, retry without losing the messages already on screen.

---

## Tables and Goals on Cards (F128)

- Available on the web and Android with cards enabled (the default). A table can show a band for the usual range and a dot for the current value beside its text. The text remains readable on clients that omit the strip.
- A row of three goal scores fits side by side when each has room. On narrower screens all three stack, keeping the same emphasis on each goal.

---

## Settings, Commitments and Tools

- **Commitments (F111)** under **Limits and tools** shows readiness, quiet hours, the daily allowance, the next check and why promises closed in the last 30 days. Change the timing and classifier there. By default, the promise check records possible commitments without adding a warning to your reply (`shadow`). The overdue watcher and automatic follow-up are off by default.
- **Follow up promises in workflow reports** and **Close leftover promises when their work ends** are separate switches, both off. The first covers new reports and shares the daily allowance with chat (five wake-ups by default). The second closes leftover plan steps when the task or goal session ends.
- An eligible worker can continue when an action you approved succeeds. It receives confirmation of the action. **Autonomous auto approval** is off by default. Turning it on requires confirmation and can approve pending and new requests, including sending mail or changing files. Tools set to Not allowed still need your attention.
- **Email and file deletion checks** are off by default. In **Settings → Guards**, choose `watch_only` to record what the check would flag. It leaves calls unchanged, keeps observations for 60 days and works independently of tool-call logging. Run `python -m nous.observability.action_check_report --days 14` to compare totals with and without scripts. The observations omit email text and file names.
- **Connected tools (F112).** The MCP client is off by default. When enabled, HTTPS remains the usual OAuth callback. Choose **Use localhost paste-back** to finish sign-in from a browser on another computer. Adjust the number of tools per server and the size of their descriptions under **Settings → Models, turns and tools**. Changes take effect immediately and skipped tools show a reason.

---

## Teams and the Sandbox (F124, F125)

Goals and team formation remain off by default. The following changes apply when you use them.

- **Reviews** are on by default. The reviewer and critic see the code changes and the owner's attached specifications, including text from PDFs. A review cannot pass work the reviewers have not read. Changing an attachment invalidates a review that used it. A follow-up review checks the fixes. P3 notes can accompany a pass. Upheld P1 and P2 findings still block completion.
- **Task budgets.** A task making progress can get more tokens at a checkpoint if there is room in the session and goal budgets. Extensions are automatic by default. Each adds 50% of the original assignment, up to three times the goal's task cap and at most 2,000,000 tokens. Review runs have a separate hard limit and get no extensions.
- **Retries.** After a failure or partial result at the cap, a retry can move to a stronger model when the team chose by difficulty. A model explicitly selected for the task or member type takes precedence. The lead sees the files and checksums to pass on and why a task is waiting.
- **Planning and cost.** Adjust tokens per session and planning rounds on a team goal. A finished goal gets a cost summary by role. Supply prices to see dollar amounts. Unpriced models show their token counts and an unknown price.
- **Internet access** starts at **Open**. Choose **Only these sites** or **Off** for a goal. Check which sites were reached or refused over the last seven days of available logs. The default in **Limits and tools → Sandbox** affects new goals only. Off also disables that goal's repository access, command relays and sandbox service calls. Nous's own web tools are separate.

---

## Recall and Memory

- **Fact extraction and graph recall** are on by default. Nous links facts to their source conversation after extraction, including facts repeated from earlier conversations. During sleep, it fills in missing links. A source link alone does not count as a similarity link.
- **Corrections** from conversation are kept as facts when correction learning is on (the default). They do not create new rules that can stop an action. Inline and later extraction use the same minimum length for a correction. Checking a card considers only rules that would refuse or abort it. Task creation also considers steering rules.
- **Sleep** is on by default. If a model gives an unusable answer about a contradiction or a proposed merge, Nous skips that decision and counts it in the sleep report.

---

## Commands and Scripts

- **Separate account** (opt-in). Set `NOUS_COMMAND_USER=nous-shell` to run shell commands, schedule guards, workflow checks, video inspection and Python scripts as the image's command user. Leave it empty to use the application's account. The workspace group lets commands and coding jobs edit shared files. Owner-only entries stay private unless explicitly handed over.
- **Python scripts** run in a separate process. `run_python` is enabled by default. Scripted data sources for cards remain off unless you enable `NOUS_A2UI_AGENT_SCRIPT_SOURCE_ENABLED`. Both kinds of script start in the workspace with the command environment. The application handles memory calls and preserves dates and identifiers in the results. Card refreshes can read memory and cannot call `learn_fact`. A `run_python` script publishes a card it built with `publish_app(app)`, under the same rules as `compose_surface`. A timeout stops the script and children still in its process group.

---

## Fixes

- Chat restores the conversation after a restart. Repeating a send or a New chat request with the same identifier does not start the work twice.
- An Update keeps late files and shows a result once. A new file added to a file-only report makes it unread again.
- Workspace reads and sends check the same open file they use. An unreadable or oversized workflow result is reported to the caller.
- A later tool call counts toward an overdue promise only when it covers the promised work.
- Background calls check the shape of a model's answer. An invalid answer is reported by field and rule, without recording its text.

---

## Tests, CI and Docs

- GitHub Actions splits **Tests** and **DB roles** into four groups each. Each check waits for all four groups to pass.
- **Web** reports on pull requests to main. Changes to the dashboard, shared chat and card examples, catalogs, the shared Android icon or the CI workflow run the web tests, type checks and build. Unrelated changes finish after the path check.
- The Android workflow runs unit tests, lint and builds. Approved main builds are signed and published separately as prereleases.
- The [chat reference](docs/reference/companion-chat.md) covers sharing, permissions, history, search and file retention. The [Android guide](docs/features/F097-android-companion.md) covers installation and updates.

---

## By the Numbers

| | v1.6.0 | v1.7.0 |
|---|---:|---:|
| Migrations (highest number) | 152 | 167 |
| Tables | 102 | 107 |
| Python test files under `tests/` | 959 | 1,006 |
| Pull requests since the previous release | 87 | 137 |

---

## Upgrade Notes

1. **Before starting the new image**, back up the database and workspace. For a custom Compose file, add the named volume `nous-chat-files` and mount it on the `nous` service at `/var/lib/nous/chat-files`. Keep it with the database when moving or restoring the installation. Set `stop_grace_period: 60s` on that service.
2. **Existing workspaces.** Run [`scripts/ops/share_workspace.sh`](scripts/ops/share_workspace.sh) once for a volume that does not yet use the shared group. If enabling the command account, stop Nous and all workspace writers first. Run the script in a one-off container on the same volume with the workspace, `claude-runner` and `nous-shell` as its first three arguments. Review any owner-only paths to pass after them and verify the resulting ownership before starting Nous. The script header gives both commands.
3. **Migrations 153–167** run at startup. They cover review attachments and coverage (153–154), resuming work and approvals (155–156), task budgets, sandbox internet and retries (157–159), chat, phone permission, steps and files (160–164), Updates (165), action observations (166) and the Read aloud voice (167).
4. **Database roles.** If you use [`db_roles.sql`](scripts/ops/db_roles.sql), rerun it after migrations, then run [`verify_db_roles.sql`](scripts/ops/verify_db_roles.sql). Expect `131 checks passed` with all migrations applied.
5. **Sandbox deployments.** Run `docker compose --profile box build` and restart the gate with the rebuilt image before restricting a goal's internet access. An older gate keeps its last accepted settings. Check saved site lists against the destinations, including redirects, shown in the [sandbox guide](docs/reference/sandbox.md).

### Connecting the companion

- Keep `NOUS_A2UI_ENABLED` on (the default) for the companion. For the shared Telegram conversation, set the same private `NOUS_TELEGRAM_CHAT_ID` on both services. Pass `NOUS_OWNER_ROUTE_SECRET` only to `telegram` and the matching `NOUS_OWNER_ROUTE_SECRET_SHA256` to `nous`. Without the bot's proof, Telegram messages stay outside the shared conversation.
- After enabling chat, grant access separately to each phone. Configure [Android push](docs/features/F097-android-companion.md#6-push-notifications) for notifications. Check which phones can receive cards before requiring proof on all card calls.

### New settings and defaults

Pass the variables you use to the `nous` service. If your Compose file lists variables individually, add each line you need, for example `- NOUS_COMPANION_CHAT_ENABLED=${NOUS_COMPANION_CHAT_ENABLED:-false}`. The sample Compose file passes the command user, card proof and extension limits. For the other new variables below, add a line if you want to set them through Compose.

| Setting | Default | Purpose |
|---|---|---|
| `NOUS_COMPANION_CHAT_ENABLED` | `false` | Shared chat and Updates |
| `NOUS_COMPANION_PROOF_REQUIRED` | `false` | Require owner, proxy or device proof for card access and push registration. Chat always requires proof. |
| `NOUS_COMPANION_UPDATES_TELEGRAM` | `true` | Also deliver reports and results to Telegram |
| `NOUS_ACTION_CHECK_MODE` | `off` | Set to `watch_only` to observe email and deletions |
| `NOUS_MCP_CLIENT_TOOLS_PER_SERVER` | `60` | Tools in use from each connected server |
| `NOUS_MCP_CLIENT_SCHEMA_MAX_CHARS` | `20000` | Maximum size of a tool's input description in characters |
| `NOUS_GOAL_COST_PRICES` | empty | Model prices per million tokens |
| `NOUS_TEAM_REVIEW_TASK_CAP` | `200000` | Tokens per reviewer or critic run, limited by the goal's task cap |
| `NOUS_TEAM_TASK_CAP_CEILING_X` | `3` | Maximum task size as a multiple of the goal's cap per task |
| `NOUS_TEAM_TASK_EXTENSION_PCT` | `50` | Percentage added per extension |
| `NOUS_COMMAND_USER` | empty | Optional command account |

Under **Limits and tools**, the new dashboard settings are `team_task_extension_mode` (`auto`), `box_net_default` (`open`), `auto_approval_mode`, `promise_reports_mode` and `promise_tidy_mode` (all three `off`). These have no environment variable. Automatic approval requires `NOUS_AUTONOMY_SETTINGS_ENABLED` (off by default).

### Changes to check after upgrading

- **Defaults.** `NOUS_TEAM_TASKS_DEFAULT` rises from 8 to 12. `NOUS_BROWSER_TASK_MODEL` is now `claude-sonnet-5-6`. The supplied Compose file now defaults `NOUS_A2UI_TELEGRAM_NOTIFY_ENABLED` to `true`, matching the application. Set it to `false` for a Telegram follow-up only when no phone accepted a card notification.
- **Retention.** Chat messages and Updates expire after 365 days. The daily sweep runs even if you turn chat off. Attachment copies also expire after 365 days and can leave sooner at the 2 GiB limit per agent. Copies from background work go first. Unused uploads expire after a day.
- **Scripts and jobs.** Even with `NOUS_COMMAND_USER` empty, Python scripts run separately and coding jobs run without administrator rights. Put system packages in the image. Python scripts use the image's installed modules. Packages installed in the shell user's own directory are available to shell commands only. Use the provided memory functions or, when the reader account is configured, the `db_query` tool.
- **Memory and reviews.** Conversation corrections are stored as facts. Team reviews check the attached specification as well as the work. Review the automatic task extensions under **Limits and tools → Team** if your budget is tight.
- **Files.** Use workspace paths for sending files and loading a local skill. Copy files from elsewhere into the workspace first.
- `pyproject.toml` and `nous.__version__` now read `1.7.0`.

---

# v1.6.0 — The Reviewed Team

**158 commits, 87 pull requests, 539 files changed since v1.5.0** (December 1 → December 17, 2026)

v1.5.0 let Nous work as a team. v1.6.0 makes the owner able to trust what the team hands back: **before a team goal can be finished, its work is frozen and checked by a reviewer and a critic**, and only a pass lets the team claim done. Beside that, a team now builds in repositories it makes itself, picks each member's model by how hard the task is, sees the files earlier tasks kept, and hands off faster; and most of Nous's settings can be read and changed on a Settings screen.

---

## Highlights

- **Team review.** Before a team goal is marked done, what the team made is frozen and checked against the goal's intent by two reserved team members, a reviewer and a critic, in at most 3 exchanges. A pass is needed before the team can claim done; the owner can still confirm a goal that waits for them. Findings go back to the lead to fix. Two failed reviews hold the goal for the owner, who sees why. On by default; the owner can turn it off live on the Team tab.
- **The Settings screen.** Recall, storage, sleep, models, records and background-work settings can be read and changed from the dashboard, with where each value comes from, and apply live. Most need no restart.
- **Teams that build code.** A goal's team can make its own private repositories, build in them, open and merge its own pull requests and deploy from them. Members see the files earlier tasks of their goal kept.
- **A model for each task.** The lead rates a task simple, standard or hard, and the harness picks the member's model from the owner's list.
- **Files on a goal.** The owner can attach files to a goal; its sessions see them and team members are given them.
- **Promises lead to action.** A promise Nous makes can wake it up later and is closed when kept (F111).
- **Recall switches.** New recall options and exact-day date handling, all off until the owner switches them on.

---

## Team Review *(on by default, #1091)*

### What happens
- **The work is frozen.** When the lead says the work is ready, the harness freezes a copy of the outputs the team named and the commits it declared. A pass on one version never covers a later one: changed work is frozen and reviewed again. A binary file, such as an image or an archive, is shown to the reviewer by its name, size, type and checksum; it does not stop the review.
- **A reviewer and a critic.** Two reserved team members use the `adversarial-review` skill, which must exist: without it the review cannot run and the goal is held with that reason. The reviewer checks the work against the goal's intent, not against how it is delivered, and the critic checks the review. At most 3 exchanges per review. The model is `auto` (Sonnet 5.5 for small work, Opus 5.5 for large) or a model of the owner's list.
- **A pass comes before done.** The lead cannot hand out a delivery task or claim the goal done without a pass of the work as it is now; neither can a delivery receipt or a check finish the goal without one. The lead is told to open pull requests, merge and deploy only after the pass; the harness checks the delivery tasks it hands out, not actions taken outside them. Work given out while the review was off is reviewed once it is on again. The review does not intercept sends. The owner can still confirm a goal that waits for them.
- **Findings go back.** What the review finds goes to the lead, who fixes it and asks again.
- **Two failed reviews hold the goal.** The goal waits for the owner. A review that could not run, a reviewer and critic that could not agree, and too little budget left also hold the goal. Why it is held is shown in words, with the harness's own reason when the review could not run.
- **Restart fixing** releases a held one-off goal. The work the team made so far stays with the goal, and the lead is told the findings it carries into the next round. A hold for the reviewers' disagreement or two failed reviews can be restarted once; a hold because the review could not run or the budget ran out can be restarted again.
- **The harness checks the commits.** For code, the lead pushes a work branch before the review and the harness checks the team's pushed commits itself. The reviewer and the critic run no command, and the reviewer runs no tests in this release.
- **Daily goals.** A pass counts for its own day only. A day that is not confirmed is closed with one journal line and one owner notice, and the goal runs again the next day. A held day the owner was told of gets no second message at midnight. A day the owner confirmed takes no new work or review until the next day.

### What the owner sees
- **Goals screen:** a team goal's page shows a review block once it has a review: its phase in words (Work in progress, Waiting for review, Being reviewed, Fixes needed, Review passed, Held: needs you), its failed reviews out of 2, why it is held, the findings as text, and a "Restart fixing" button, confirmed first, shown only when it can be used.
- **Team tab:** the card "Review a team's work before its goal is marked done" has two settings, an on/off switch and the reviewer's model. Both apply live with no restart. Turning the switch off asks to be confirmed; a goal that is already held stays held, and a team's goal is then marked done without a review, as before, and its journal says so.

### Under it
- **Migrations 150 and 152** add the review's records (cycles, reviews, findings, observations, sends) and the review flow. Tables: 89 in v1.5.0, 102 now.

---

## Goals with a Team (F124)

### Building and delivering code
- **A team makes its own repositories:** `goal_plan new_repository` reserves a private repository for the goal, and the team builds, opens and merges its pull requests there and deploys from it (#1050, #1036, #1088, migration 148)
- **A deploy member sends a build member's files** through any connected service (#1037)
- **Hand-off of outputs** between tasks, built-in member types, and a goal that finishes on its own when its team confirms it (#1033)
- **Tasks can wait on earlier tasks and start by themselves** (#1030); a team waits for its dependencies and closes confirmed goals (#1009)
- **Members see what earlier tasks kept:** files kept by earlier tasks of the goal are listed with where they came from and their checksum, so a member no longer retypes them (#1086, migration 149)
- **Faster hand-off:** a team session no longer waits 20 seconds between hand-offs, the planning pass that was done twice is now a fixed step with no model call, and the done check keeps a one-line summary per member run (#1087)

### Models, permissions and briefs
- **A model by difficulty:** the lead rates each task `simple`, `standard` or `hard`; the harness picks the member's model from the owner's list: the lead's named model first, then the member type's, then by difficulty (#1089, migration 151)
- **Fewer refusals:** for names, sizes, shared folders and read-only calls (#1049); skills for members, files for members that can go online (#1051)
- **Briefs:** a brief may name a variable, a commit hash or a digest (#1026); only standing findings on private details count (#1005, #1033)
- **Plain wording:** the Team tab says "Needs a goal with the sandbox." where it read like a warning, and the lead says which choices it made itself (#1088)

### Goals and files
- **Files attached to a goal:** the goal's sessions see them, team members are given them (#1046, migration 146)
- **Held tasks are dropped** when their member gets new work; an answer to a spent goal session starts a fresh one; blocked closes reach the owner (#1048, migration 147)
- **A goal that works every day** closes the day when the owner confirms it, and Finish goal ends it (#1031)
- **Telegram:** goals can finish on a verified Telegram delivery, including a video (#1017, #1019); larger kept files are streamed for delivery (#1018)
- **Provider jobs:** a goal can form a team and resume assigned provider jobs (#1020)

---

## The Separate Box (F125)

- **Two boxes, several goals:** a goal gets its own user, folder, network and snapshots (#1003)
- **Services and credentials:** the owner can list services with credentials for sandbox tasks, including revocable provider credentials for CLI tasks, and allow goals file operations and same-origin GET and other HTTP methods through the relay (#1012 to #1016, #1021, #1022, migrations 129 to 133)
- **Members get more tools:** notes, the team's online files, ffmpeg and tesseract, and an hour of prompt cache (#1029, #1035)
- **A provider's refusal** reaches the sandbox command through the relay (#1027)
- **Standing resources:** an owner goal can use the sandbox and background resources that stand (#1023, migration 139)

---

## The Settings Screen

- **A Settings page** in the System group of the dashboard lists settings with their label, help text, range and unit, where the value comes from ("Default", "Set on the server" or "Set here"), and a button to go back to the server's value. Changes apply live. A saved value that is not in use says why (#1052 to #1055).
- **Cards:** What Nous recalls (#1059), What Nous stores (#1060), Sleep and memory upkeep (#1061), Models, turns and tools and Records and server (#1062), Background work and goals (#1063), and more heartbeat rows (#1057, #1063)
- **Commands the agent runs** inherit an allowed list of environment variables only, and the read-only database login is passed to them when it is set (#1056)

---

## Memory and Recall

- **Said-date:** a fact with no date of its own shows the day it was said (#1045). Off by default.
- **Memory review fixes:** duplicate spans, zero confidence, stale scans, the profile card and recall order (#1066)
- **Graph history links** are kept, and recall stops counting an edge twice (#1073, #1074, #1075). Off by default.
- **Recall switches:** decision grouping, relevance, correction labels and live type floors (#1068, #1072). Off by default.
- **Exact-day dates:** an exact day, point corrections, moves and sleep guards, in several rounds of fixes (#1067, #1070, #1077 to #1083). Off by default.
- **Sleep verdict calls** get room for the model's thinking, and a skipped pair is logged (#1076)
- **Access counting** locks rows in id order and waits at most a second (#1084)
- **Promises (F111):** a promise can wake Nous and be closed when kept (#1039, migration 145)
- **Outside judge (F118):** evidence fixes, owner switches for reports and decisions, and a check of the grades follow-up tasks get (#1040, #1065)
- **Files:** `read_file` reads workspace images and PDFs (#1042); `send_email` reads its body from a workspace file (#1024)

---

## Fixes

- Cache writes count in a run's tokens, spend and caps (#1025)
- Team members read files of earlier sessions of the same goal (#1043) and a service's reply to a call that carried a team file (#1044)
- One cache break detector per session (#1085)
- A kept sandbox output is not lost when a team task ends (#1008); censor refusals are finalized and brief matching is faster (#1010)
- Granted resource links stay out of member diagnostics (#1011) and come back to members that need them (#1006)

---

## Tests, CI and Docs

- CI installs `pypdf`, and one test reads a real PDF (#1047)
- A test of the cancelled-judging case waits for the judge's first record, not for busy (#1034)
- The served eval saves candidates that were not shown and duplicate emissions (#1069)
- The README covers goals, teams, the sandbox, code delivery and connected services (#1038)
- Team review is covered by tests for the freeze, the commit check, the finish gates across midnight, and the owner's notices

---

## By the Numbers

| | v1.5.0 | v1.6.0 |
|---|---|---|
| Migrations (highest number) | 127 | 152 |
| Tables | 89 | 102 |
| Pull requests since the previous release | 30 | 87 |

---

## Upgrade Notes

- **Migrations 128 to 152** run at startup.
- **On a deployment that ran `scripts/ops/db_roles.sql`,** run it again after the application has applied the migrations, then `scripts/ops/verify_db_roles.sql`, which now reports `127 checks passed` (120 in v1.5.0). The new review and keep tables are for the application only; the `db_query` reader gets no grant on them.
- **Team review is on by default.** A team's goal now needs a pass before it is marked done. To go back to the earlier behaviour, turn "Review a team's work before its goal is marked done" off on the Team tab; no restart is needed. A goal already held stays held.
- **Changed defaults:** `NOUS_TEAM_SIZE_DEFAULT` is now `5` (was `3`), `NOUS_TEAM_SESSION_BUDGET_DEFAULT` is `2000000` (was `1000000`), `NOUS_TEAM_TASK_CAP_DEFAULT` is `300000` (was `150000`), `NOUS_CONTINUATION_MAX_TOKENS_PER_ROOT` is `1000000` (was `400000`), `NOUS_PROMISE_GATE_DEFAULT_DUE_MINUTES` is `1440` (was `60`) and `NOUS_HEARTBEAT_DAILY_TOKEN_BUDGET` is `500000` (was `50000`).
- **New settings (28):**
  - Goals and files: `NOUS_GOAL_ATTACHMENT_MAX_MB` (`10`), `NOUS_GOAL_ATTACHMENTS_TOTAL_MB` (`25`), `NOUS_EMAIL_MAX_BODY_FILE_MB` (`2`), `NOUS_PROMISE_WAKE_MAX_PER_DAY` (`5`).
  - The Settings screen: `NOUS_SETTINGS_OVERRIDES_IGNORED` (`false`); `true` starts Nous without the values saved on the screen.
  - Outside judge: `NOUS_OUTSIDE_JUDGE_LINEAGE_GRADES_ENABLED` (`true`).
  - Recall, all off or neutral by default: `NOUS_RECALL_DEEP_MIN_FACTS`, `NOUS_RECALL_DEEP_MIN_CHUNKS`, `NOUS_RECALL_DEEP_MIN_DECISIONS`, `NOUS_RECALL_DEEP_MIN_EPISODES` (each `0`); `NOUS_RECALL_DEEP_CHUNK_PER_EPISODE_ENABLED` (`false`), `NOUS_RECALL_DEEP_CHUNK_REPEAT_THRESHOLD` (`0.9`), `NOUS_RECALL_DEEP_CHUNK_PER_EPISODE_MAX` (`5`); `NOUS_RECALL_DEEP_SOURCE_DATES_ENABLED` (`false`); `NOUS_RECALL_DEEP_CORRECTION_LABELS_ENABLED` (`false`), `NOUS_RECALL_DEEP_CORRECTION_LABEL_MIN_SIMILARITY` (`0.6`); `NOUS_RECALL_DEEP_DECISION_GROUPING_ENABLED` (`false`), `NOUS_RECALL_DEEP_DECISION_GROUPING_THRESHOLD` (`0.9`); `NOUS_RECALL_DEEP_LINKED_DECISION_RELEVANCE_ENABLED` (`false`), `NOUS_RECALL_DEEP_LINKED_DECISION_MIN_SIMILARITY` (`0.0`); `NOUS_KEYED_FACT_LEG_RARE_FIRST_ENABLED` (`false`), `NOUS_KEYED_FACT_LEG_COMMON_KEY_LIMIT` (`25`).
  - Graph and dates, all off by default: `NOUS_GRAPH_SKIP_INACTIVE_WALK_ENABLED`, `NOUS_GRAPH_PRUNE_KEEP_HISTORY_ENABLED`, `NOUS_GRAPH_ADJACENCY_MAX_PER_PAIR_ENABLED`, `NOUS_GRAPH_CONTRADICTION_VETO_ENABLED`, `NOUS_TEMPORAL_EXACT_DAY_DATES_ENABLED`, `NOUS_TEMPORAL_SAID_DATE_ENABLED`.
  - The review's two settings and the other team switches live on the Team tab and have no environment variable.
- **Removed settings:** 22 settings that nothing read any more were removed (#1052, #1066). A line for one of them in a compose or `.env` file is ignored.
- **Compose:** this release's `docker-compose.yml` lists the new settings with their defaults. A deployment with its own compose file needs a line for each. The sandbox now runs two boxes, `nous-box1` and `nous-box2`, in place of one, still behind the compose profile `box`, and the `nous` service mounts the sockets and status folders of both under new paths (`/run/nous-boxes...`) in place of the one box's: a deployment with its own compose file copies those lines. A server that ran the profile of v1.5.0 should read the upgrade step in `docs/reference/sandbox.md`.
- **Behaviour that changes without a flag:** the review above; members choose their model by difficulty; commands the agent runs see only an allowed list of environment variables; a team session hands off at once.
- **Everything marked off** stays off until its setting or switch is changed.
- `pyproject.toml` and `nous.__version__` now read `1.6.0`.

---

# v1.5.0 — The Agent Team

**30 commits, 30 pull requests, 336 files changed since v1.4.0** (November 24 → December 1, 2026)

v1.4.0 let Nous work toward something over days. v1.5.0 lets it **work as a team**: a goal can have a coordinator that plans, gives each member a task of its own and reads what they report, while the owner watches from a Teams screen. Beside that, a task can be given a role, a model and the only tools it gets, a goal's team can run commands in a separate box, the owner answers a goal's requests on the Goals screen, and Nous writes short profiles of the people, places and projects it knows.

---

## ✨ Highlights

- **Goals with a team (F124).** A coordinator gives the members of its team tasks, within the goal's limits on members, tasks, planning rounds and tokens, reads their reports and decides what comes next. Ships off: the owner's switches on the dashboard.
- **The Teams screen.** The goals with a team, and for one of them what it does now, its tasks, the messages, the members and what the coordinator asks. A goal with a team is started from New goal.
- **Worker options (F123).** A background task or a workflow step can be given a role the owner approved, a model of the owner's list and a list of the only tools it gets. Ships off.
- **The separate box (F125).** Four containers beside Nous, behind the compose profile `box`, for the shell commands of a goal's team: the box itself, its web proxy, snapshots and restore, and git for listed repositories. The owner picks the goal on a Sandbox tab, and a member of its team runs commands there and keeps files from there with two tools. Ships off, behind the profile and the owner's switch.
- **Fewer questions to the owner (F115).** Background work may send files and mail to the owner alone without a proposal, and a proposed call that could not run goes back to the model. Two switches, both off.
- **Answers on the Goals screen (F114).** What a goal's sessions wait on the owner for stands at the top of its page, with Approve, Reject and a field for an answer, and is due at once in quiet hours too.
- **Any command on a goal that exists (F115).** The owner can allow it from the goal's page, and sets how many goals at a time and for how long on Limits and tools. Off with its setting.
- **Entity profiles (F119).** The last sleep phase writes short, dated profiles of what the facts talk about, on by default; the owner reads and corrects them on the dashboard; their use in turns is off.
- **Tool loading (F120).** A model call can send a core set of tools in full and let the model load the others when it needs them. Ships off, with a mode that only measures.
- **When a fact was said.** Every fact writer that knows it stores the time.

---

## 👥 F124 — Goals with a Team *(off by default)*

### The coordinator and its tasks
- **A session started with a team stays one:** the session's own row says so, written when it starts, so it holds after a restart, a pause or a change of the switch. A goal without a team makes the same requests and gets the same tools, limits and texts as before (#997)
- **The first task of a session** runs on the main model, may only read files and proposes the split of the work. The coordinator, which is the session's decision turns, then gives out tasks (#997)
- **`task_assign`** gives a member a task with a title, a brief, what done means, a list of tools, and optionally a role, a model and input files; **`team_status`** lists the session's tasks, how each stands and what is left to give out. Both exist only in a coordinator's decision turn. A turn that is tried again gets the task it already gave out (#1000)
- **What a member may use:** the web, the browser where the owner allowed it to this goal, reading and writing files, memory search and the list of decisions, and reading back a long result or a procedure; and for a member of the goal that has the sandbox, `box_run` and `box_keep` (F125, #1001). Claude models only. One list cannot both read private things and send things out (#1000)
- **What the coordinator may use** follows one rule, whatever the policy modes say: no tool that sends things out and none that starts other work; the two send tools only as the owner's setting for sends to the owner allows. A goal's tool grants and its any-command mode do not apply, and a goal with a team cannot also run any command (#997)
- **A member's run** writes in a folder of its own, gets its checked input files as text (at most 8 files of 20,000 characters, 60,000 together), and is compared before each run with what was checked. At its token limit, its rounds or its tool calls it is asked for its report (#991, #997)
- **States are read, not kept:** how a task stands and what it spent come from its run's row. After a restart a run with no worker left is queued again once; it ends as failed after that, or when its tools act outside Nous, and the coordinator hears of it (#1000)

### What goes online, and what comes back
- **The check of a brief:** before a member that can go online gets its task, the owner's setting decides: do not start it (the default), check its brief, or start it without a check. The check is one more call to a Claude model that looks for details the task does not need. A check with no answer starts nothing, and a limit bounds the requests of a day (#990, #1000)
- **Reports as data:** every line of a tool's result reaches a coordinator behind a prefix, and the reports of members that can go online stand in a block of their own (#997, #1000)
- **Memory:** a team's turns and runs store nothing by themselves. What the coordinator stores with its own tools after such a member has a run says so: the source `outside_report` for a fact, a tag for a decision, a prefix for a document. Such a fact is kept beside what is known, replaces nothing, and is always shown with `[outside]` (#997)
- **Records:** the tool-call log keeps no text of a brief, the model-call log none of the check; what a check quoted is cleared after 14 days, and a team's texts 90 days after its goal ended (#1000)

### The owner's settings
- **The Team tab of Limits and tools:** "Use a coordinator and a team for goals" (off), "Before a member that can go online gets its task" (do not start it), and the model of the check; and the numbers of teams: checks a day, and the starting values of a new goal for members, tasks and planning rounds in one session, tokens in one session and tokens of one task. They apply with no restart; a change that loosens a protection asks first. A goal keeps the numbers it was made with (#1000)

### The Teams screen and starting one
- **The Teams screen** in the Autonomy group: the goals with a team; one team with what it does now in a sentence, the owner's actions, its numbers, what the coordinator asks, how the work went (a bar for each task and a line for each message, with a replay), the tasks, the messages and the members. Routes `GET /teams` and `GET /goals/{ref}/team`, behind the owner guard (#1000)
- **New goal with a team:** a checkbox on the form, Research and Writing as starting points (Coding says "Not available yet."), and Start, which makes the goal and approves it. A refused approval leaves the draft and says so (#1000, #1001)
- **The Goals screen** marks a goal with a team, links to it, and says why none of its sessions starts while teams are off. Approval requests name their tool by its label, with the exact name at the call (#1000)
- **The log** is a copy made after the fact of the rows that hold what was said; nothing else depends on it. One team's session that only waits for the owner's answer is left out of `NOUS_GOALS_MAX_ACTIVE_SESSIONS`, so one more than the limit may run after the answer, and never more (#1000)
- Not built: starting a team from chat, members that ask for more while they work, coding teams

---

## 🎭 F123 — Worker Options *(off by default)*

- **A role, a model and only these tools:** `spawn_task` and a workflow's subtask steps take `persona`, `model` and `only_tools`; `spawn_sync` takes the model and the tools, `schedule_task` and every other workflow step the model. Work that is given none of them is unchanged (#989, migration 126)
- **Roles** are skills the owner approved, each at the version they approved. An edit of the skill changes nothing until the owner approves the new version (#989)
- **Tool lists:** each tool states whether it reads private things and whether it sends things out, and one list may not hold both. No list holds a tool that runs code, starts other work or stores work for another turn. Five starting sets: research, memory, writing, coding, and box, which only a team's member can be given. A listed tool still needs what the turn needs today, and a call outside the list is refused in every policy mode (#989, #1001)
- **The prompt** of a task whose list can send things out is built without stored memory (#989)
- **On the dashboard:** the switch, the models, the sets and the roles are on a new Team tab of Limits and tools, read at each use, with no environment setting. It needs `NOUS_SUBTASK_HARDENING_ENABLED`. While the switch is off, work that asked for options does not run without them (#989)
- **Undo:** the Team tab undoes the last change of each of its settings, as an ordinary change: checked, asked about when it loosens a protection, and recorded. The route `POST /autonomy/log/{id}/undo` does the same for a limit or a tool's setting (#989)

---

## 📦 F125 — The Separate Box *(off: compose profile `box` and the owner's switch)*

### The box and its programs
- **The box** (`box/server.py`) runs one shell command per request as a user of its own, with limits on time, memory and processes, and ends everything below a command when it ends. The application's client is `nous/box/` (#996)
- **The gate** (`box/gate.py`) is the box's web proxy and its only way to a network. It checks every address it connects to; the home network is open or closed by the owner's setting, the server itself is always closed (#992)
- **The keeper** (`box/keeper.py`) takes snapshots of the work folder every 30 minutes when commands ran and at a session's start, keeps them for 48 hours and then one a day for 14 days, and restores a folder beside the live one, changing nothing that exists. Its store is on the server's own disk, so it is not a backup (#994)
- **The relay** (`box/relay.py`) does git over http for a list of repositories of one code host and holds the key. A push may only create branches under `nous-box/`; pull requests, comments and merges are not part of it. While the code host is named, git of a command asks the relay for that host (#993, #1001)
- **The host's guard** (`scripts/ops/nous-sbx-guard`, with a boot unit and a timer) holds the firewall rules of the box's networks (#992, #998)
- **Compose:** four services under the profile `box`, read-only, with memory, process and log limits, no published port, and images built from `box/` alone. The box, the gate and the relay start closed, open when their own checks have passed, and stay closed while a host value they need is empty (#998)
- **Host steps,** each with its check and its undo: `docs/reference/sandbox.md` (#998)

### The Sandbox tab and the members' tools
- **The Sandbox tab of Limits and tools:** one sentence about the state, and four settings: use the sandbox (off), the goal (a draft or active one with a team), the home network (open or closed, open at the start) and the repositories (none at the start). They are set on the dashboard only and apply within a minute; turning it on and adding a repository ask first. The folder belongs to the first goal picked. Route `GET /autonomy/sandbox`, behind the owner guard (#1001)
- **`box_run` and `box_keep`:** a shell command in the box, and one file of it kept in the task's folder (at most 10 MB, with 20 files and 50 MB a task). Only the run of a team task whose list names them has them, given by `task_assign` to a member of the picked goal; they exist only where the box's socket is mounted. A list with one of them holds no tool that reads memory or files and no `write_file`, and the task's brief is checked as any other's that goes online (#1001)
- **At each call,** while one is open and before a file is written, the owner's switch, the goal and its team, the task's tools and that the run goes on are asked again; a call that is not allowed any more is ended. Nothing runs in the application instead (#1001)
- **A run with the box** gets 60 minutes (or `NOUS_SUBTASK_MAX_TIMEOUT`, if less), at least 60 model rounds and at least 80 tool calls; its token limit is the task's. A command may take 1,800 seconds, 30 seconds less than `NOUS_TOOL_TIMEOUT`, or what is left of the run but for three minutes for its report, whichever is least. The text of the checked input files is in the box before its first model call; without the box such a run makes no model call (#1001)
- **Evidence:** a command of the box counts as evidence of a test run, a commit and a push, with the exit code of the answer, and of nothing else (#1001)
- Not built: the rest of the screen (the block list, limits, connections, devices, snapshots and restore, stopping commands)

---

## 🎯 F114, F115 — Goals and Asking the Owner

### Goals
- **Answers on the Goals screen:** a goal's page starts with what its sessions wait on the owner for. An approval request shows its tool, the call and its reason, and when it expires, with Approve and Reject; a question shows its text, with a field and Send. The list marks a goal that waits, and the navigation shows a count. They use the routes the Telegram bot uses. On whenever goals are on (#972)
- **Due at once:** a goal session's approval requests and questions are sent at once, in quiet hours too, and their window starts then. Every other chain keeps quiet hours (#971)
- **Any command on a goal that exists** *(`NOUS_GOAL_COMMANDS_ENABLED`, off)*: the owner allows it from the goal's page with the same typed sentence and hours as on the create form. An approved goal's time starts at once and runs while it is paused; a draft's starts at its approval; a goal the agent proposed cannot be allowed. How many goals at a time (1 to 20, `NOUS_GOAL_COMMANDS_MAX_GOALS`) and the longest time (1 to 2,160 hours) are limits on Limits and tools, with the host's values as starting values (#982)
- **Schedules and sessions:** a pending schedule made in a goal's session no longer keeps the session open or holds the next start. Cancelling a goal stops the schedules its sessions made; pause and confirm done leave them running (#987)

### Asking the owner *(two switches, off)*
- **"Send files and mail to me without asking":** a background turn may send a file of its workspace to the owner's chat, and mail when every recipient is one of the owner's own addresses (at most ten, saved on the same card, and on the email allowlist as before). Anything to anyone else still asks (#985)
- **"Check that a request can run before asking me":** a proposed call with an argument the tool does not take, a time that cannot be read or a file that is not there goes back to the model. The same check runs again before an approved call is dispatched, and a proposed schedule says what its runs may do (#985)
- Both are on a card "Asking me" of Limits and tools, work without each other, apply with no restart and need `NOUS_AUTONOMY_SETTINGS_ENABLED`. Turning the sends on and adding an address ask first. Routes `/autonomy/entries`, behind the owner guard (#985)

---

## 🗂️ F119 — Entity Profiles *(writer on by default, use in turns off)*

- **The writer:** the last sleep phase writes a profile of each entity with at least ten active facts: up to eight lines, each citing 1 to 3 facts and dated from them in code. One background-model call decides whether the key names an entity and writes its lines; at most 40 calls are made in any 24 hours, and an entity is asked about at most once in 24 hours. A line that cites a fact no longer live is dropped. `NOUS_ENTITY_PROFILE_WRITER_ENABLED=false` switches it off (#974, migration 123)
- **On the dashboard:** Browse gains a Profiles tab with search and filters. A profile opens to its dated lines and the facts they cite. The owner removes or restores a line or a whole profile and says a key is not an entity; no later write undoes it, and each correction applies from the next turn (#978, migration 125)
- **In turns** *(`NOUS_ENTITY_PROFILE_USE`: `off`, `trace` or `on`)*: a chat or MCP turn whose message names a profiled entity gets up to 3 profiles in a section after Relevant Facts, at most 400 tokens scaled with the context window. `trace` records what would have been shown and sends nothing (#976)

---

## 🧰 F120 — Tool Loading *(off by default)*

- **Watch only** (`NOUS_TOOL_LOADING_ENABLED`, then the mode on the Tool loading tab of Limits and tools): for the kinds of call the owner switches on, each call records how many tools it would have left out, their estimated tokens, and whether it read its tools from the prompt cache. The card weighs the saving by that and says how many turns then used a tool that would have been left out. No request changes. It records only with `NOUS_MODEL_CALL_LOG_ENABLED` on (#975, migration 124)
- **On:** in a switched-on kind, a turn sends the core set and the pinned tools in full and the others deferred, with a loader, `load_tools`, whose description lists them. What a turn may use, and every check on a call, are as before. It needs the SDK client and a model that passed the smoke script `scripts/ops/tool_loading_smoke.py` (Sonnet 5.5, Opus 5.5, Fable 5.2); a refused request sends every tool in full for the rest of the turn. A chain decision, a goal session's turns and a turn with its own tool list never defer (#979)

---

## 🧠 Memory

- **When a fact was said:** every writer that knows it stores `mentioned_at`: the turn's time inside a turn, the episode's start or end or the time of the write after it, the latest of its sources for a derived fact. It is never invented and never goes into the event dates (#973)
- **An optional script for older facts:** `scripts/backfill_mentioned_at.py` fills rows written before, per agent. A dry run by default; writing needs a manifest file, and the same script undoes it. The application never runs it (#977)

---

## ⚙️ Models and Tools

- **The effort setting** is now sent to the models whose API default is medium (Opus 5.5 and Haiku 5.5) at every level, so `NOUS_EFFORT=high` applies to them. Requests to other models are unchanged (#981)
- **Text numbers and booleans:** a text value for an argument whose schema says integer, number or boolean (`"48"`, `"false"`) is converted before the handler runs, when it parses and meets the schema. `recall_deep` answers a clear error for hours or a limit that is not a number. Tools of other MCP servers get their arguments as sent (#970)
- **One call, one input:** a call's input is repaired once, before the call is authorised; the checks, the records and the tool see that one call. One that cannot be repaired into a call of its tool is answered with an error and recorded as bad input (#985)
- **Structured calls:** the two models known to refuse a forced tool are asked in the prompt from the first call after a start (#986)
- **MCP servers:** the Integrations screen sets how long a call to a server may take, 1 to 600 seconds (#983)

---

## 🖥️ Dashboard

- **The Graph screen** goes on past the newest memories when they touch nothing older, up to the limit chosen (#988)
- Teams, the Team, Sandbox and Tool loading tabs, the card "Asking me", the Profiles tab and the requests on the Goals screen are described above

---

## 🧪 Tests, CI and Docs

- The Tests job may take 45 minutes, and a test of a backoff no longer depends on the clock (#995)
- `scripts/eval/eval_brief_judge.py` runs the check of a brief over 40 made-up briefs, six of which the operator supplies (#990)
- The F121 spec, detached tool calls, is in `docs/features/`; it is not built (#980)

---

## 📊 By the Numbers

| | v1.4.0 | v1.5.0 |
|---|---|---|
| Migrations (highest number) | 122 | 127 |
| Pull requests since the previous release | 37 | 30 |

---

## Upgrade Notes

- **Migrations 123 to 127** run at startup.
- **On a deployment that ran `scripts/ops/db_roles.sql`,** run it again once migration 126 is applied, then `scripts/ops/verify_db_roles.sql` (120 checks, 115 before). The grants of the `db_query` reader name columns, so the new column `nous_system.dag_nodes.worker_options` stays unreadable until then and a `SELECT *` on that table through `db_query` fails; a query that names its columns works. The script itself is unchanged (#989). The new tables of 123, 124 and 127 are not reader tables.
- **If the login proxy's rules list paths,** it must let `/teams` through as it does `/goals` (#1000).
- **Dependencies:** none added or changed.
- **Compose:** this release's `docker-compose.yml` lists the new settings with their defaults, so each can be set from `.env`; a deployment with its own compose file needs a line for each. The `nous` service gains six mounts for the box, empty while the profile is off, so its container is made again once. An ordinary `docker compose up` starts none of the box's services (#998).
- **New settings:**

| Setting | Default | |
|---|---|---|
| `NOUS_ENTITY_PROFILE_WRITER_ENABLED` | `true` | the profile writer (#974) |
| `NOUS_ENTITY_PROFILE_MIN_FACTS`, `..._MAX_PROFILES`, `..._MAX_CALLS_PER_DAY`, `..._MAX_LINES`, `..._MAX_TOKENS`, `..._SOURCE_LIMIT` | `10`, `150`, `40`, `8`, `300`, `40` | its bounds (#974) |
| `NOUS_ENTITY_PROFILE_OWNER_KEYS` | empty | entity keys that name the owner (#974) |
| `NOUS_ENTITY_PROFILE_USE` | `off` | profiles in turns: `off`, `trace`, `on` (#976) |
| `NOUS_TOOL_LOADING_ENABLED` | `false` | the Tool loading tab; the mode on it starts at Off (#975, #979) |
| `NOUS_GOAL_COMMANDS_MAX_GOALS` | `1` | goals that may run any command at a time, a starting value (#982) |
| `NOUS_BRIEF_CHECKS_PER_DAY` | `200` | checks of team briefs in one UTC day (#1000) |
| `NOUS_TEAM_SIZE_DEFAULT`, `NOUS_TEAM_TASKS_DEFAULT`, `NOUS_TEAM_ROUNDS_DEFAULT` | `3`, `8`, `12` | starting values of a new goal with a team (#1000) |
| `NOUS_TEAM_SESSION_BUDGET_DEFAULT`, `NOUS_TEAM_TASK_CAP_DEFAULT` | `1000000`, `150000` | its tokens in one session and of one task (#1000) |

- **Set on the dashboard only, and off:** the two switches of "Asking me" (the owner's addresses start empty), worker options, teams (with what happens before a member that can go online: do not start it), and the sandbox. All need `NOUS_AUTONOMY_SETTINGS_ENABLED`, and no switch needs a restart. An owner who saved tool sets of their own adds the set `box` (`box_run`, `box_keep`, web search, web fetch and reading back a long result) (#1001).
- **Behaviour that changes without a flag:**
  - the entity profile writer runs in each sleep, with at most 40 background-model calls in any 24 hours (#974);
  - turns on Opus 5.5 and Haiku 5.5 run at the configured effort: with `high`, more thinking and output than before; the first request after the change writes the prompt cache again (#981);
  - `NOUS_GOAL_COMMANDS_MAX_HOURS` is now the starting value of a limit the owner changes on Limits and tools; a host that wants its value to stay a bound names it in `NOUS_AUTONOMY_CEILINGS`, for example `goal_commands_max_hours=24` (#982);
  - with goals on, a goal's approval requests and questions are sent at once in quiet hours (#971), its page shows and answers them (#972), and cancelling a goal stops its sessions' schedules; a session that only a schedule kept open closes at the first tick of the goal driver, by the usual rules (#987);
  - new facts carry the time they were said where the writer knows it, so a fact written long after its episode no longer reads as later than the episodes that followed (#973);
  - text numbers and booleans are converted for tools of Nous, and `recall_deep` refuses a limit outside 1 to 50 sent as text (#970);
  - `persona` and `only_tools` are refused with the reason where they are not taken, also while worker options are off (#989);
  - the dashboard has a Teams entry, the Team, Sandbox and Tool loading tabs, the card "Asking me" and the Profiles tab; approval requests name their tool by its label.
- **To use a team:** goals on (`NOUS_GOALS_ENABLED` and what it needs), `NOUS_AUTONOMY_SETTINGS_ENABLED` and `NOUS_SUBTASK_HARDENING_ENABLED`; then on the Team tab "Give each task a role, a model and its own tools" and "Use a coordinator and a team for goals". Members that can go online start only after the owner changes "Before a member that can go online gets its task".
- **Before worker options are switched on,** read the skills to be approved as roles. **Before going back to v1.4.0,** switch them off and let the tasks and workflow steps that carry options end, or cancel them (#989).
- **To set up the separate box:** follow the host steps of `docs/reference/sandbox.md` (two file systems, the guard, the host values `BOX_*`, the build with the profile named). Every host value is empty by default, and the box stays closed until what it needs is set. Then, on the Sandbox tab, turn the sandbox on and pick the goal (#998, #1001).
- **Everything marked off** stays off until its setting or switch is changed.
- `pyproject.toml` and `nous.__version__` now read `1.5.0`.

---

# v1.4.0 — The Goal-Driven Agent

**37 commits, 37 pull requests, 419 files changed since v1.3.0** (November 14 → November 23, 2026)

v1.3.0 let Nous reach past its own tools. v1.4.0 lets Nous **work toward something over days**: the owner sets a goal, approves it, and Nous works on it in sessions of its own under limits the owner chose, while the owner watches from a Goals screen. Beside that, an outside judge grades Nous's decisions and finished task reports in shadow, the owner can set the limits of background work from the dashboard, and the routes that change things ask for proof that the owner is the caller.

---

## ✨ Highlights

- **Goals (F114).** A goal has a charter, a plan, a journal and limits. Once the owner approves it, a goal driver starts background sessions toward it, one task after another, and records what each session did. Ships dark.
- **The Goals screen.** A list of goals beside one pane: create a goal from a preset or custom limits, approve, pause, resume, stop, run a session now, add a note, change the budget or deadline. A panel says what the goal is doing now, and the sections fold.
- **Goals the owner can shape.** One session a day at a set time of day, session settings changed on an existing goal, outward tools allowed for one goal, and one goal at a time that may run any command until an end time. Each is its own setting, all off.
- **Limits and tools (F115).** The owner sets eleven limits of background work and switches a tool off for background work from the dashboard, with a record of each change. Ships dark.
- **An outside judge (F118).** Decisions Nous resolves, and the reports of finished background tasks, are graded later by a separate judge with fixed instructions, in shadow: nothing Nous does changes. A second judge, TypeSafe's Jev model, can run beside it, and the Autonomy screen shows both judges' numbers and a card for the second judge's settings.
- **What a finished job costs (F117).** Tokens per finished task, workflow step and goal session, and how many had an outside check; plus a status line that tells a background turn how many rounds and tool calls it has used.
- **Owner proof on routes that change things.** Routes and companion actions that change state or start work require the owner's secret or the login proxy's secret; chat and the inbound MCP server check for it under one setting that starts in warn mode.
- **Companion devices.** A phone pairs with a code the owner opens on the Integrations screen, and its device token counts as proof for the companion's actions.
- **An About screen** with the version, the build and what Nous runs on.

---

## 🎯 F114 — Goals *(off by default)*

### The store and the driver
- **Goals as rows:** a goal, its sessions (at most one open at a time) and an append-only journal that names who made each change. Limits are columns: Small, Medium and Large presets or custom values (#930, migration 113)
- **The goal driver** ticks every `NOUS_GOALS_TICK_SECONDS`: it journals each goal's channel, acts on the owner's stop and cancel, closes finished sessions, ends a chain whose task ran past its limit, pauses a goal on a stop condition (deadline, total budget, a stall of sessions with no plan step closed, errors in a row) and starts the sessions that are due (#932, #943)
- **A start is held** by the day's token budget, the day's session count, quiet hours, the day's job launches, the open sessions across goals (`NOUS_GOALS_MAX_ACTIVE_SESSIONS`) and free places in the task queue (`NOUS_GOALS_QUEUE_HEADROOM`). The owner's run-now skips the wake, the day's count and quiet hours, and nothing else (#932, #943)
- **Each session is a chain of tasks.** Its first task carries the charter, the plan and the journal, quoted as data and capped at 12,000 characters; the goal's own tools `goal_note` and `goal_plan` write the journal and the plan. A plan step closes only when a completed task or workflow of the session is cited (#946)
- **The owner's chains keep their room:** `NOUS_GOALS_RESERVED_SLOTS` continuation slots are never taken by a goal's chain, and a goal session's reports go to the goal's journal instead of the owner's chat (#946)
- **A host command,** `python -m nous.goals.seed`, creates, lists, shows and changes goals (#930)

### The Goals screen and its routes
- **Routes** under `/goals`: list, options, one goal, create, and one route per owner action (approve, pause, resume, confirm done, stop, cancel, run now, budget, deadline, note). A refusal by the store is a 409 with the store's sentence (#936)
- **The screen:** state in words and colour, spend against budget, deadline, the charter, the plan with its evidence, sessions and the journal. Actions that spend or end something show one sentence and wait for Yes (#936)
- **Follow-ups:** a goal that is gone is dropped and said once, the read-failure line says which read failed, and the bare address shows the goal last shown in the tab (#937)
- **What the goal is doing now** *(`NOUS_GOAL_ACTIVITY_ENABLED`)*: `GET /goals/{ref}/activity` and a panel with the current task or workflow by name, what it waits for, when the last tool call ended, counts of calls and failures, coding jobs started, the newest calls and links to the Work screen. It carries tool names, times, counts and outcomes, never a call's input, result or error text. The goal's sections fold (#959)
- **On a phone and a wide screen:** the activity panel, the goal forms and the costs panel were reworked to read and fit at both widths (#961)

### Pacing and session settings *(`NOUS_GOALS_PACING_ENABLED`)*
- **A goal that works once a day,** from a time of day in `NOUS_GOALS_TIMEZONE`: at most one timer session per local day, not before that time. A day a hold kept from starting before local midnight is owed and carried for one day at most (#957, migration 120)
- **Change how it works:** `POST /goals/{ref}/sessions` changes sessions per day, the shortest gap, job launches per day, quiet hours, the stall limit and the once-a-day time on an existing goal, with one journal row. The change applies from the next start (#957)

### Tools and commands for one goal
- **Outward tools for one goal** *(`NOUS_GOAL_TOOL_GRANTS_ENABLED`)*: the owner allows one goal's background sessions to use `send_file`, `send_email`, `browser_task` or a tool of a connected MCP server without asking, when the goal is created or later. Never the shell or Python. A grant skips only the class rule for that goal's own chain; every other check still applies (#949, migration 117)
- **A goal that may run any command** *(`NOUS_GOAL_COMMANDS_ENABLED`, up to `NOUS_GOAL_COMMANDS_MAX_HOURS`, 24 by default)*: chosen only on the create form, with a typed sentence and a number of hours, counted from approval. One goal at a time. It ends at the end time, on Stop, cancel, confirming done, or a pause the driver makes. It needs goals, the autonomy settings, the tool guard and per-goal tools on, and `NOUS_OWNER_ENTRY_MODE=enforce` with both owner digests set (#950, migration 118)

### The default goal prompt
- **How a goal's work runs:** a short built-in text, read in the first task of each goal session and in every follow-up turn, says how a goal session works: a task runs, then a follow-up turn reads its result and decides what runs next; only a follow-up turn starts tasks or workflows; a plan step is closed by citing a completed task or workflow of the session; the limits are shown to the follow-up turn (#967)
- **The owner can change it:** a card "Default goal prompt" on the Identity screen shows the text in use, whether it is the built-in one, and offers Save and Reset to the default, each asking first. At most 1,500 characters; a change applies from the next first task and follow-up turn with no restart. Routes `GET`, `PUT` and `DELETE /goals/prompt`. No migration and no setting (#967)

---

## 🎚️ F115 — Limits and Tools *(off by default)*

- **Eleven limits of background work** on a new Limits and tools screen: rounds of tool use per turn, tool calls per background task, a chain's decisions, follow-up tasks, levels, tokens and decisions in a row without progress, a chain's lifetime, the time to answer a question or proposal, and the time limits of a task. Each is a whole number inside a range. A change is checked, written with a record, and applied in place with no restart (`NOUS_AUTONOMY_SETTINGS_ENABLED`) (#947, migration 116)
- **Host ceilings and locks:** `NOUS_AUTONOMY_CEILINGS` caps a limit, and a ceiling wins over the owner's value. `NOUS_AUTONOMY_LOCKED_TOOLS` keeps a tool off whatever the owner sets (#947)
- **The tool guard** (`NOUS_TOOL_GUARD_ENABLED`, needs the settings flag): a tool the owner sets to Not allowed is not offered to background work, and a call to it is refused with the code `tool_guard`. The guard applies to background work only. If the saved settings cannot be read at start, background work is held from every tool until they can (#947)
- **Routes** under `/autonomy`, behind the owner guard (#947)

---

## ⚖️ F118 — The Outside Judge *(shadow, off by default)*

### The first judge
- **Decisions:** when an interactive turn resolves a decision as success, partial or failure, a judge with fixed instructions reads the decision's own fields and the calls, ledger rows and tasks of the session that recorded it, redacted and bounded, and gives `success`, `partial`, `failure` or `cannot_tell` with a confidence. The verdict is stored beside the agent's own grade in `nous_system.judge_verdicts`; no grade, calibration, strategy card or reply changes (`NOUS_OUTSIDE_JUDGE_MODE=shadow`, `NOUS_OUTSIDE_JUDGE_MODEL`, `NOUS_OUTSIDE_JUDGE_DAILY_CALLS`, default 100) (#958, migration 121)
- **Task reports** *(`NOUS_OUTSIDE_JUDGE_REPORTS_ENABLED`)*: the report of a background task that finished as completed is judged as `supported`, `not_supported` or `cannot_tell`, from what the task did up to its completion. Reports use at most half the daily limit. The finish checks' verdict is kept on the row for comparison and is not shown to the judge (#963)
- **An hourly pass** queues what a restart lost, and decisions graded by the owner, the review route or an automatic check, which are judged without that grade. At most five a pass, and nothing past half the daily limit (#963)
- **Reply limit:** the built-in judge's reply may be up to 1,500 tokens (#964)

### The second judge, Jev
- **Beside the first** *(`NOUS_OUTSIDE_JUDGE_SECOND=jev`, with `TYPESAFE_API_KEY` and `NOUS_OUTSIDE_JUDGE_JEV_MODEL`, default `jev-1.14.0`)*: the same redacted, bounded record is also sent to TypeSafe at `api.typesafe.ai`, which answers with a verdict and a confidence. Each judge has its own rows and its own daily limit, and a failure of the second leaves the first and the agent as they were (#960)
- **Settings on the Autonomy screen** *(`NOUS_OUTSIDE_JUDGE_SETTINGS_ENABLED`)*: a card "A second opinion on decisions" switches the second judge on and off, sets its model and daily limit, and saves, replaces, removes and checks its API key, sealed with the MCP credentials' key file. Each change applies at once. A change that starts the sending, or raises the limit while it sends, needs the owner's yes, asked with a sentence that says what is sent to which company (#962, migration 122)
- **The hourly pass for decisions:** with the reports setting on, the second judge also runs the hourly pass over graded decisions, at most five a pass, at its own name, version and daily limit. The confirmation sentence says so. A request the second judge has sent when it is replaced or Nous stops now ends with its row, and `docker-compose.yml` gives the `nous` service 30 seconds to stop. Jev's instruction version moves from `jq-2` to `jq-3`. No migration and no new setting (#968)

### The panel
- **"The outside judge"** on the Autonomy screen, read-only, above the second judge's card: decisions judged, agreement with outcomes, the share it could not tell, today's calls against the limit, a verdict bar, agreement by who graded, where the judge disagreed (each decision named by its own text), task reports and the hourly pass, the second judge and where the two judges differed, and the cost (#965)

---

## 📉 F117, F113 — Finish Checks, Loop Numbers and a Status Line *(off by default)*

- **Two fixed finish checks** *(shadow, `NOUS_FINISH_CHECKS_MODE`)*: when a background task finishes with a validated report, one check looks for a file the report says was written and that does not exist, and one for a task whose every writing or sending call failed while the report names no failure. The verdict (`clean`, `flagged` or `not_checked`) is recorded as labels only in the task row's metadata. Nothing else changes (#954)
- **What a finished job costs** *(`NOUS_LOOP_NUMBERS_ENABLED`)*: `GET /dashboard/loop-numbers` and a panel on the Autonomy screen count, for tasks, workflow steps and goal sessions, the finished units, the tokens of everything that ended over the finished ones (cached input is not counted), and the share with no outside confirmation (#956)
- **A status line for background turns** *(`NOUS_STATUS_LINE_ENABLED`)*: each model call of a task, workflow step, scheduled run or continuation turn carries one line saying the round, the tool calls used of the limit, what happens after the last round and the task's changes so far. It exists in the outgoing request only, never in the saved conversation, and each line once sent is sent again unchanged on later calls (#956)

---

## 💓 F116 — Stale Pending-Action Findings *(off by default)*

- **The record:** migration 119 adds `heart.pending_resolutions`, one row per fact or episode that a filter, the `learn_fact` tool or the owner closed, with the reason (#953)
- **Three filters for the heartbeat's self-initiated check,** each `off`, `shadow` or `on`. Kind (`NOUS_HEARTBEAT_PENDING_KIND_MODE`) leaves out rule, preference and person facts and the heartbeat's own triage notes. Age (`NOUS_HEARTBEAT_PENDING_AGE_MODE`) hides old status lines, old facts and ongoing episodes and facts that read as a question, with `NOUS_HEARTBEAT_PENDING_SNAPSHOT_TTL_HOURS`, `..._FACT_MAX_AGE_HOURS` and `..._EPISODE_MAX_AGE_HOURS`. Supersession (`NOUS_HEARTBEAT_PENDING_SUPERSEDE_MODE`) hides superseded or inactive facts. In shadow the counts by reason are recorded and every finding still surfaces. An error keeps the item (#955)

---

## 🛡️ Owner Proof

- **Owner decisions need the owner's proof:** intention decisions, heartbeat configuration, search weights, undo restores, and the companion's approve, reject, answer, cancel and approval-choice actions require the owner's secret or the login proxy's secret (which must come with a JSON content type). The API holds only the SHA-256 of each secret (#934)
- **More routes:** decision review, fact, profile card, censor and identity writes, subtask cancel, schedule delete and run, heartbeat operations and the sleep trigger, rubric changes and the reads of stored prompt, response, message and tool-result text require the same proof. A test checks that every route of the app declares its check (#944)
- **Chat and the inbound MCP server** *(`NOUS_OWNER_ENTRY_MODE`: `off`, `warn` or `enforce`, default `warn`)*: `warn` logs and counts a call with no proof, by the class of its session, with one Telegram line a day; `enforce` requires the owner's or the proxy's secret on the chat routes, and `/mcp` takes the owner's secret or its own key (`NOUS_MCP_SERVER_SECRET_SHA256`). `POST /schedules` and the companion verb `app.act` require proof in every mode. The Telegram bot sends the owner's secret; `python -m nous.ping SESSION_ID MESSAGE` posts one chat message from the bot's container (#935)
- **Logs:** the HTTP client's request lines are redacted in the log record (#935)
- **Fetches of a URL the model supplies** go through one checked path: they connect only to public internet addresses that were checked, check every redirect hop, bound the body and use one deadline. `web_fetch`, `learn_skill`, the browser egress proxy and the MCP client use the same rule (#938)

---

## 📱 Companion Devices

- **Pairing:** the owner opens an 8-character code (valid five minutes), the device redeems it once and receives a token that the server keeps only as a SHA-256. A paired device's token counts as proof for the companion's card actions and for nothing else; revoking takes effect on the next call (#940, migration 115)
- **The Android app** pairs from its Settings, seals the token with a Keystore key and sends it only to the server it paired with, only over https (#941)
- **A Devices section** on the Integrations screen shows a code once with a countdown, lists devices with when each was paired and last seen, and revokes a device after asking (#945)
- **First push registrations** of one installation made at the same moment no longer fail, and two new installations at the cap are counted correctly (#948)

---

## 🔌 MCP Client and Shell

- **Sign-in to a server that answers without credentials** and publishes its resource metadata at the well-known address: the client discovers its authorization server as it does after a 401. A server with no credential says "No key stored and not signed in." where sign-in is offered (#951)
- **The lineage shell names its rule:** a refused command says which rule refused it, and the policy-violation event gains a `reason_code`. More read-only forms are accepted: combined short git flags, bare `git remote`, `git branch` list forms, `git ls-tree`, `git ls-files`, `git -C` the repository top, and `cut` (#931)

---

## 🖥️ Dashboard

- **About:** a new screen at the end of the System group with the version, the build (commit and build time, when the deployment sets `NOUS_BUILD_COMMIT` and `NOUS_BUILD_TIME`), how long Nous has been running, the agent's name and configured models, the Python, PostgreSQL and pgvector versions, the database schema (the highest migration applied), and links to the release notes and the source. Route `GET /dashboard/about` (#966)
- Goals, Limits and tools, the Autonomy screen's judge and costs panels, and the Devices section are described above

---

## 🧪 Tests

- The decode-slot tests wait until every slot is back, not until one is free (#942)
- The classification time bound allows for a slow shared runner (#939)

---

## 📊 By the Numbers

| | v1.3.0 | v1.4.0 |
|---|---|---|
| Migrations (highest number) | 112 | 122 |
| Pull requests since the previous release | 17 | 37 |

---

## Upgrade Notes

- **Migrations 113 and 115 to 122** run at startup (number 114 is not used).
- **Dependencies:** `tzdata>=2024.1` is added, for the time zones of goal pacing. Rebuild the image, or reinstall.
- **Behaviour that changes without a flag:**
  - the routes listed under Owner Proof require the owner's or the proxy's secret. With neither `NOUS_OWNER_ROUTE_SECRET_SHA256` nor `NOUS_MCP_CLIENT_UI_SECRET_SHA256` set to a digest, they refuse every call (403) and the companion's owner actions answer `OWNER_PROOF_REQUIRED`. The login proxy adds its secret, so the dashboard sends nothing new; the README says what the dashboard needs without the proxy (#934, #944);
  - `NOUS_OWNER_ENTRY_MODE` defaults to `warn`: calls to chat and `/mcp` with no proof are logged and counted, and one Telegram line a day reports the counts. Set `enforce` to refuse them; the Telegram bot already sends its secret (#935);
  - `POST /schedules` and the companion verb `app.act` need the owner's or the proxy's secret in every mode (#935);
  - from the Android companion, the five owner actions are refused until the phone is paired (#934, #941);
  - a fetch of a URL the model supplies is refused unless the host resolves only to public addresses (#938);
  - the HTTP client's request lines are redacted in the log (#935);
  - the lineage shell's refusal text names a rule; the dashboard has About, Goals and Limits and tools entries and a Devices section on the Integrations screen; the Identity screen's goal prompt card appears only with goals on.
- **To use goals:** set `NOUS_GOALS_ENABLED` (it also needs continuation, intentions, the result inbox and subtasks). Per-goal tools, commands, pacing and the activity panel each have their own setting; per-goal tools also need the autonomy settings and the tool guard; `NOUS_GOAL_COMMANDS_ENABLED` is forced off unless goals, the autonomy settings, the tool guard and per-goal tools are on and `NOUS_OWNER_ENTRY_MODE` is `enforce` with both owner digests set. Pacing needs `NOUS_GOALS_TIMEZONE`.
- **To use the outside judge:** set `NOUS_OUTSIDE_JUDGE_MODE=shadow`. The second judge also needs `NOUS_OUTSIDE_JUDGE_SECOND=jev` and `TYPESAFE_API_KEY`, or `NOUS_OUTSIDE_JUDGE_SETTINGS_ENABLED` and the dashboard card; **turning it on sends a redacted copy of each decision to TypeSafe**.
- **Everything marked off** stays off until its setting is changed. This release's `docker-compose.yml` lists the new settings with their defaults, so each can be set from `.env`; a deployment with its own compose file needs a line for each. It also gives the `nous` service a 30 second stop time (#968).
- `pyproject.toml` and `nous.__version__` now read `1.4.0`.

---

# v1.3.0 — The Connected Agent

**17 commits, 17 pull requests, 115 files changed since v1.2.0** (November 12 → November 14, 2026)

v1.2.0 made Nous's work legible. v1.3.0 lets Nous **reach past its own tools**: it can use the tools of external MCP servers that the owner adds and allows, from a new Integrations screen, with stored keys, sign-in and a switch for images. Beside that, two ways for text the user never said to be stored as theirs are closed, and Nous starts to record which sessions read content from outside.

---

## ✨ Highlights

- **An MCP client (F112).** The tools of an external MCP server appear to the agent as `mcp__<server>__<tool>`. The owner adds a server, sees every tool before anything is stored, and allows tools one by one. Ships dark.
- **The Integrations screen.** A list of servers beside one pane: add a server, check it, allow or refuse each tool, switch it off, refresh its tools, remove it.
- **Credentials for a server.** An API key or other headers, stored encrypted; or OAuth sign-in with PKCE, by dynamic registration or a client ID metadata document.
- **Images from a server reach the model.** A switch per server, off: a screenshot from a desktop-control server arrives as an image, decoded and rebuilt from its pixels first.
- **Only the user's words count as the user's.** Compaction no longer feeds a model-written summary to the fact extractor as the user, and the inbound `nous_teach` tool can no longer name a source that admission trusts.
- **Outside-content tagging, in shadow.** Nous records per session whether it read content from outside (web, documents, network reads, spawned work, MCP tools) and logs how many facts would be tagged. Off by default.
- **A check of subtask reports, in shadow (F113).** A background subtask's validated report is compared with what the subtask did, and the result is recorded as an event.
- **Consolidation as a sleep journal.** A chart of the last 30 sleeps, one sentence per sleep, and a report that opens in place.

---

## 🔌 F112 — MCP Client *(off by default)*

### Core
- **Tools of external servers** as `mcp__<server>__<tool>`, over streamable HTTP, registered at boot from stored rows. With `NOUS_MCP_CLIENT_ENABLED` off, nothing of the client is imported and no tool is registered (#913, migration 109)
- **Where they may run:** interactive turns and approved actions; never through Nous's own inbound MCP server; in background work (subtasks, DAG nodes, schedules, heartbeats, continuations) only for a server the owner marked for it. A name the client has not registered is refused everywhere (#913)
- **Treated as outside:** every `mcp__` tool counts as an external side effect and as outside content (#913)

### Adding and changing servers
- **Routes** under `/integrations/mcp`: list, probe (connects once, shows what would be registered, writes nothing), create (the approval), change, refresh and remove. A change applies without a restart (#915)
- **Refresh is conservative:** a new tool arrives not allowed, a vanished one stops being allowed, and a changed definition keeps its permission and is reported (#915)
- **Behind the login proxy:** every route but one needs a secret header whose SHA-256 is in `NOUS_MCP_CLIENT_UI_SECRET_SHA256`; unset, they answer 503. The exception is the client ID metadata document, which a provider fetches with no credential (#915, #923)
- **Host-side ceilings,** both optional: `NOUS_MCP_CLIENT_PINNED_SERVERS` limits which servers and tools can register, `NOUS_MCP_CLIENT_BACKGROUND_SERVERS` which servers background work may use (#915)

### Credentials
- **Stored API keys and headers,** sealed with AES-256-GCM under a key file on the host (`NOUS_MCP_CLIENT_KEY_FILE`). A sealed row is bound to the agent, the server's name, its address and the kind of credential. A stored value is never returned by a route or written to an audit event. A server that answers 401 or 403 is shown as refused, with no retry loop (#917, migration 110)
- **OAuth sign-in:** authorization code with PKCE (S256), discovery from the server's 401, a dynamically registered client or the owner's client id. Tokens live in the same sealed row. A failed refresh marks the server as needing sign-in; a tool call never starts a login (#919)
- **Client ID metadata document:** for providers that take one instead of registration. `NOUS_MCP_CLIENT_ID_METADATA_URL`, empty by default. When Nous serves the document, the proxy must let that one path through with no sign-in (#923, #924)

### Reach
- **An `http://` address** only for a host named in `NOUS_MCP_CLIENT_ALLOW_PRIVATE_HOSTS`. Sign-in stays https only (#925, migration 111)
- **Images:** for a server whose images switch is on, the PNG and JPEG images of a tool result go to the model after its text. Each is decoded, scaled to at most 1568 pixels a side and encoded again from its pixels alone. Off for every server until the owner turns it on (#928, migration 112)

### The Integrations screen
- **Add a server:** name and address, "Check server" lists every tool as it would be registered or why it would be skipped, each with an allow box that starts empty (#916)
- **Per server:** switch off and on, allow in background work, refresh tools, remove, a key or sign-in. **Per tool:** allow or don't allow (#916, #917, #919)
- **A list of servers beside one pane,** one line per tool that opens to its description and schema, with a search field and an allowed filter from nine tools up (#926)

---

## 🛡️ Memory Integrity

- **Compaction:** the summary of an earlier compaction is a user-role message that the model wrote. It reached the fact extractor as `User:`; it is now left out. A tool-result block, should one ever reach the extractor, is labelled as tool output (#910)
- **`nous_teach`:** the caller's `source` is kept as a description behind an `mcp:` prefix, so it can never equal a source that admission stores without scoring. A taught fact that admission rejects is now answered with "Fact not stored" (#911)
- **Outside-content tagging** *(shadow, off by default)*: tools are classified by whether they read outside content, the session's list is recorded at dispatch and carried on the compaction, session-end and summary events, and the extractors log how many facts would be tagged. Nothing stored changes. `NOUS_OUTSIDE_CONTENT_TAGGING_MODE` (#912)

---

## ✅ F113 — Subtask Report Check *(shadow: an event only)*

- Once a background subtask's validated report is persisted, the claim verifier checks its summary and findings against the session's ledger and emits one `subtask_report_claim_check` event. No score, outcome, retry or prompt changes. It has no setting of its own: it runs where report checking does (`NOUS_CLAIM_VERIFICATION_REPORTS_ENABLED`, on by default) (#914)

---

## 🖥️ Dashboard and Companion

- **Consolidation is a sleep journal:** a chart of the newest 30 sleeps (facts, graph links or duration), one sentence per sleep under its day, and a report in plain words that opens in place (#922)
- **Companion:** the list of live surfaces moves from a row of chips to a drawer on a phone and a sidebar on a wide screen, and the top bar stays in place (#909)

---

## 📚 Docs

- The quickstart lists the four containers compose starts, `nous-scorer` among them (#921)
- The order for turning on the client ID metadata document (#924)

---

## 📊 By the Numbers

| | v1.2.0 | v1.3.0 |
|---|---|---|
| Migrations | 108 | 112 |
| Pull requests since the previous release | 112 | 17 |

---

## Upgrade Notes

- **Migrations 109 to 112** run at startup.
- **Dependencies:** the `runtime` extra now needs `mcp>=1.30`, `cryptography>=42` and `Pillow`. Rebuild the image, or reinstall with the `runtime` extra.
- **Behaviour that changes without a flag:**
  - from a session's second compaction on, the fact extractor no longer reads the previous summary (#910);
  - a fact taught through `nous_teach` with a source such as `user_stated` is scored like any other `mcp` fact (#911);
  - a taught fact that admission rejects is answered with "Fact not stored" instead of an id (#911);
  - a `subtask_report_claim_check` event is emitted for each validated background subtask report, on a default install (#914);
  - the dashboard has an Integrations entry; with the MCP client off, the screen says so;
  - the Consolidation screen and the companion shell look different.
- **To use the MCP client:** set `NOUS_MCP_CLIENT_ENABLED`, and `NOUS_MCP_CLIENT_UI_SECRET_SHA256` with a proxy that adds the secret header to the requests it has authenticated. Stored keys and sign-in also need `NOUS_MCP_CLIENT_KEY_FILE`, a file mounted read-only into the container. Sign-in also needs `NOUS_A2UI_PUBLIC_BASE_URL` set to an https address: it redirects to `<that address>/integrations/mcp/oauth/callback`. See `docs/reference/environment-variables.md`.
- **Everything marked off** stays off until its setting is changed. The repository's `docker-compose.yml` lists the container's environment explicitly and passes none of the new settings, so each one needs a compose line as well as a `.env` line.
- `pyproject.toml` and `nous.__version__` now read `1.3.0`.

---

# v1.2.0 — The Legible Agent

**112 commits, 112 pull requests, 776 files changed since v1.1.0** (October 22 → November 12, 2026)

v1.1.0 made Nous accountable for the work it does on its own. v1.2.0 makes that work **legible**: the owner can see what Nous did and why, turn by turn and call by call; memory serves fewer wrong rows and says where each one came from; and every dashboard screen has one calm look, with memory drawn as the connected web it is.

---

## ✨ Highlights

- **The agent work view (F108).** Every tool call is recorded with the reason the model gave for it, every model call with what it was for and what it cost, and one record per turn. Two new screens read them: Work (sessions and a session's trace) and Model calls.
- **Tool notes (F108).** Nous detects the tool mistakes it repeats, reviews them into short capped notes during sleep, and reports guard patterns to the owner. Ships dark.
- **A memory pass, end to end.** Three waves of fixes and flags on the read and write paths: recall stops re-serving, mis-ordering and dropping rows; writes fail closed on uncertain evidence; facts can carry when they were said and the span they hold true for; a cross-encoder can order what is served.
- **Memory write health.** A daily rollup, six rules and a latched hard-delete detector, shown on the dashboard and the companion with an acknowledge action.
- **Frame continuity (F110).** The turn log records why each frame was chosen. A short reply can keep the frame of the turn it answers, within a session and across the session roll. The new behaviour ships dark.
- **An obligation ledger (F111).** Commitments Nous makes are recorded, and a promise gate watches replies for them in shadow mode. The stage-2 classifier and the overdue watcher ship dark.
- **`db_query`.** A read-only database tool on its own Postgres login, so Nous can answer questions about its own state without write access.
- **One look, and a graph that looks like memory.** All 18 dashboard screens moved to a light chart-paper look. The Graph screen draws memory as one connected, brain-like mass in three dimensions.

---

## 🔎 F108 — Agent Work View

### Recording *(flag-gated)*
- **Tool calls:** every call with the model's reason, including refused, gated and failed calls, and one record per turn (#870)
- **Model calls:** every call with its purpose and cost (#871); full prompt and response text kept 7 days (#872)
- **One recorder:** the model-call table is the single recorder, the context endpoints read it, and the 15 recording bugs found on the way have regressions (#873)
- **Retention:** turns, tool calls and model-call numbers 30 days; model-call text and a call's full result 7 days (#882)

### Screens
- **Work:** a sessions list and a session trace (#875, #878). A continued session sorts first, shows its latest message, and search covers every turn (#885)
- **Model calls,** with a Cache tab and Patterns (#877, #879)
- **Navigation** regrouped into six groups; memory health in tabs, a Changes tab, and Activity split (#880)

### Tool notes *(off by default)*
- Repeated tool mistakes are detected, reviewed into capped notes, and guard patterns go to the owner (#881)
- A Tool notes procedure with keep-or-retire (#884); the review sees how each offered tool is called (#887)

---

## 🧠 Memory

### Retrieval
- **Recall selection** stops re-serving, mis-ordering and dropping rows (#833); recall failures reach the retrieval trace instead of looking like empty results (#827)
- **Own conversation left out:** `recall_deep` and the pre-turn context no longer return the conversation they are called from (#854, #857)
- **HNSW horizon:** hybrid vector legs widen it so filtered searches return the rows they ask for (#824)
- **Pre-turn context** keeps fresh decisions, bounds fact pinning and traces why items were dropped (#829); it can search on the user's words or the prompt's task instead of a keyword bag *(flags, off)* (#834)
- **Precision controls** for `recall_deep`: a leg cut, a top-k with type floors and a section order *(off)* (#861)
- **Cross-encoder order-only:** the cross-encoder can order Heart's served rows without selecting them *(off)* (#865)
- **Spreading activation v2 (F105)** and **associative edges v2 (F106):** flagged changes, all off, with a replay harness (#808, #809, #841)

### Time
- **Facts record when they were said and the span they hold true for** *(off)* (#839)
- **Facts are read by their date span and shown in date order:** date leg, resolver and rendering *(flags off)* (#848)
- **Supersession can follow event time:** overlapping spans resolve by start date, disjoint spans coexist *(off)* (#847)
- **Merged facts** can show the dated facts they were built from (#843, migration 098)

### Write path
- **Fail closed:** fact writes and merges no longer supersede on uncertain evidence (#831)
- **Profile facts are learned again** (#832), and a bounded **profile card** is written by a sleep phase from cited profile facts *(off)* (#836, #840)
- **Deactivation records why** on the row, and the stale scan keeps person and preference facts (#828)
- **Leaked tool-call markup** is stripped on the write paths, with a script to clean stored rows (#855)
- **Admission confidence** can score grounding as ROUGE-L precision *(off)* (#867)
- **Embeddings** fail fast on read paths within a budget; write-side failures are logged and recoverable (#826)
- **Episodes** stay per session (#825); sleep consolidation remembers refusals and a sleep run starts once (#835)

### Write health
- A daily rollup, six rules and a latched hard-delete detector (#858), on the dashboard and the companion with an acknowledge action (#859)

### Graph
- Densifier edges follow their relation's direction and edges to missing rows are pruned (#846)
- A deliberated decision is linked again on its final description (#851)

---

## 🧭 F110 — Frame Continuity

- The task frame matches write, draft, spec, send, deliver, add and edit (#889, migration 105)
- The turn log records why the frame was chosen, the critic's frame and whether the turn failed (#890, migration 106)
- Frame selection and the critic see the message the user is replying to (#891)
- The frame carries over short replies within a session, for at most three turns *(off)* (#892)
- A new session's first turn sees the channel's last reply *(off)* (#893)
- The `db_query` reader reads the turn log's numbers, never its text (#894)

---

## 🤝 F111 — Obligation Ledger

- An obligation ledger, a commit tool and a promise gate in shadow mode (#897, migration 107)
- An overdue watcher and a stage-2 classifier, both off, with detector fixes (#906, migration 108)

---

## 🛠️ Tools and Runtime

- **`db_query`:** a read-only database tool on its own Postgres login (#816); it logs the tables a statement reads (#868)
- **Tool descriptions** say when to use each tool; old names resolve through aliases; `recall_recent` and `resolve_decision` merge into `recall_deep` and `resolve_decisions` (#822, #823)
- **SmartCompress:** cuts the model can undo, line order kept, every cut marked, exception lines and the real last line kept (#818 to #821)
- **Lineage shell:** owner-listed write dirs, read programs and refused-command heads (#817)
- **DAGs:** wait nodes and typed waits (#813); the PR check can wait for the Claude Code job that opens the PR (#799)
- **Continuation turns** that wait for the owner: the stall gate skips asks (#814)
- **F103:** a flag-only prompt-injection and secret screen for `web_fetch` and `browser_task` (#805)
- **F107 guards:** a run-level guard for scheduled script jobs, shadow mode and a Guards screen, guards for heartbeat dynamic checks (#810 to #812)

---

## ⏱️ Scheduling
- **F101: schedule concurrency and catch-up policies** (inspired by Paperclip routines). Each recurring schedule has a `concurrency_policy`: `coalesce_if_active` (the default), `skip_if_active` or `always_enqueue`. It also has a `catch_up_policy`: `skip_missed` (the default) or `enqueue_missed_with_cap`. Behaviour changes with the defaults: a fire that comes due while the previous run is still active is now coalesced and recorded, where before it was deferred and fired late. The previous run can be the run's subtask or a DAG it created, and a run that is only *pending* counts too, so it now uses up the slot. A `max_fires` schedule counts only the runs that started. `always_enqueue` cannot be combined with `continuation_turns`. Stale runs never block a schedule. `schedule_task` takes the policies and `list_tasks` shows them. `POST /schedules/{id}/run` starts a manual run, which obeys the policy. Migration 091 adds the columns and `execution_dags.schedule_id`. The new behaviour sits behind `NOUS_SCHEDULE_POLICIES_ENABLED` (default on); set it to false for the old behaviour.

## 📈 Learning From Experience
- **Procedure versioning and create-time dedupe (F102).** Every procedure body write is a new version in `heart.procedures.version` and `heart.procedure_versions` (migration 092; existing rows backfilled as version 1). `update_body`, `append_notes` and the new `restore` take an optional `expected_version` and refuse a stale write with `ProcedureConflictError`. `store()` replays an `idempotency_key`, and with `NOUS_PROCEDURE_DEDUPE_ENABLED` (default on) merges an auto-learned procedure into a same-named or near-duplicate (cosine ≥ 0.85) auto-learned one instead of inserting a duplicate. A one-off dry-run report, `scripts/diag/procedure_dedupe_report.py`, lists the existing duplicate clusters. Adopted from paperclipai/paperclip's runner-created skills.

---

## 🖥️ Dashboard and Companion

- **One look: chart paper.** All 18 dashboard screens have a new look: a light chart-paper ground, white rounded cards, an Atlantic-blue sidebar, Archivo and Red Hat Mono, frame colours with their names in plain words, and no symbol icons. The dark look and its switch are gone; a stored choice or a `?look=` link is ignored. The companion's default theme matches it, and its old theme stays as `nous-dark`. (#898 to #904)
- **Graph in three dimensions.** `GET /dashboard/graph` chooses memories instead of links: it grows outward from the newest memories along their strongest links and returns every link among them, with chunks left out unless asked for. The screen draws them as one brain-like mass; a tapped memory sends activation along its links. The 3D library loads only on that screen, and Cytoscape is removed. `limit` now counts memories (1 to 3000), and the response's stats changed. (#886, #907)
- **Video in the companion:** workspace files, https links and YouTube or Vimeo embeds (#896)

---

## 📏 Measurement and Evaluation

- A served-precision eval library for `recall_deep` and the pre-turn entry points (#856)
- A HaluMem harness that replays through the production write path (#866)
- A tracked BEAM harness that ingests through the production write path (#842)

---

## 🔧 Fixes

- The critic's stable prompt goes in the cached system block (#883)
- `db_query` formats a result off the event loop (#876)
- The memory write-health check gets 120 seconds for its cold first run (#862)
- A fact's novelty is 1.0 when nothing comparable exists (#838)
- The pre-turn recency resolver tags a chain of three or more facts the same in any order (#849)
- Settled task scores read a window that ends 14 days ago (#798)
- Claim verifier hardening (#796, #802); the merge gate reads inline Codex P1 comments on the current head (#795)

---

## 📊 By the Numbers

| | v1.1.0 | v1.2.0 |
|---|---|---|
| Migrations | 090 | 108 |
| Pull requests since the previous release | 129 | 112 |

---

## Upgrade Notes

- **Migrations 091 to 108** run at startup.
- **Database roles:** `db_query` reads through its own Postgres login, which `scripts/ops/db_roles.sql` creates; the tool is offered only when `NOUS_READER_DB_PASSWORD` is set. See `docs/reference/database-roles.md` before running the script.
- **Behaviour that changes without a flag:**
  - schedule policies (`NOUS_SCHEDULE_POLICIES_ENABLED`, default on) coalesce a fire that comes due while the previous run is active;
  - procedure dedupe (`NOUS_PROCEDURE_DEDUPE_ENABLED`, default on);
  - `recall_recent` and `resolve_decision` are aliases of `recall_deep` and `resolve_decisions`;
  - `GET /dashboard/graph`: `limit` counts memories, and the stats fields changed (see `docs/reference/rest-api.md`).
- **Everything marked off** stays off until its flag is set. With an explicit `environment:` list in `docker-compose.yml`, a new setting needs a compose line as well as a `.env` line.
- **Dashboard:** the dark look is gone. The bundle is rebuilt by `docker compose build`.
- `pyproject.toml` and `nous.__version__` now read `1.2.0`.

---

# v1.1.0 — The Accountable Agent

**129 commits, 129 pull requests, 685 files changed since v1.0.0** (September 5 → October 22, 2026)

v0.1.0 was "The Thinking Agent", v0.2.0 "The Remembering Agent", and v1.0.0 the stable version, with the architecture complete and running in production. v1.1.0 makes Nous **accountable for the work it does on its own**. When it says it did something, that claim is checked against a durable record of the calls that really ran. A send reaches its recipient at most once, and a risky step can wait for the owner's answer. Its background work is scored by a separate, deterministic scorer it cannot write to. It records why it started each piece of work and follows up when the results arrive, while outward actions go to the owner as proposals. It learns lessons from its recurring jobs, and when a job keeps failing it checks the job, tries a fix and keeps the fix only if later runs fail less.

---

## ✨ Highlights

- **A harness for unattended work.** A durable execution ledger records side-effecting calls. Every tool's risk class is declared once, sends are idempotent, and claims are verified against the calls whose arguments show the effect. Plans can park on an owner approval and resume when it arrives, and an undo journal snapshots the before-state of what the agent changes.
- **Intentions and continuation (F099).** Every spawn records why it was started. When the results come back, a continuation turn follows up, and an outward action becomes a proposal the owner approves from Telegram, the companion or REST. Ships dark.
- **Scored by a separate scorer.** Each finished background subtask gets one deterministic score from a separate scoring job, built to run under its own database role so the agent can read its scores but not change them. Two things count as verification: a pull request Nous opened that the owner merged, and weekly owner spot-checks, which earn credit for agent-written checks of each kind. The dashboard's new Autonomy view shows the scoreboard.
- **Procedure learning that has to earn it.** A lesson gate makes every new procedure cite its evidence and refuses a lesson an existing procedure already teaches. Recurring background jobs become a new source of lessons, and a job that keeps failing is checked and fixed, with the fix judged on later runs.
- **A browser of its own (F100).** `browser_task` runs a separate agent loop that drives headless Chromium. The loop runs behind an egress proxy and a kernel-level network filter, and the caller gets back only a bounded summary. Ships dark.
- **Android companion (F097).** A native Android beta with server push. Companion assets now survive a rebuild.
- **Strategy cards.** Lessons distilled from resolved decisions, found by their closeness to the query and held to the same floor as procedures. Ships dark.
- **Faults surface instead of hiding.** A fault detector for faculties that fail silently, and an event-loop watchdog that dumps every stack and exits on a stall. Background loops now survive cancellations nobody sent them.

---

## 🧾 Harness: Honest Execution

### Harness Phases 0–3
- **Phase 0:** an SMTP timeout, and `send_email` classed as external
- **Phase 1a:** an `ExecutionContext` per turn; tools called outside the offered set are measured, with warn or enforce modes
- **Phase 1b:** a durable execution ledger for side-effecting tool calls (migration 074)
- **Phase 2a:** tool classes declared once (`none` < `write` < `external` < `irreversible`, plus spawns), with a per-context policy at the dispatch choke point (warn by default)
- **Phase 2b:** idempotent sends, so a logical send reaches its recipient at most once (migration 075)
- **Phase 2c:** evidence-aware claim verification: a claim counts as backed when any capable call's arguments show the effect
- **Phase 2.8:** a compensation registry that can undo a successful call, and a proceed-default for approvals (migration 080; off by default)
- **Phase 3:** park-and-resume, where approval nodes wait durably on a person's answer (migration 076; off by default)

### Ledger, Undo and Visibility
- **Harness tab** on the dashboard: approvals and the durable ledger
- **Ledger detail** *(opt-in)*: each call's redacted command and output, shown on the Ledger page (migration 086). An error row keeps a redacted 300-character excerpt.
- **Passive undo journal** (on by default): before-state snapshots of the files, schedules and checks the agent changes, with an owner-run restore
- `write_file` keeps the file's owner, bounds its path lock and snapshots only what can be reverted; `read_file` pages contiguously and holds its bounds

---

## 🔁 F099 — Intentions and Continuation

Every background spawn carries its reason and its result, and the agent can follow up on its own work under the owner's control. All of it lands dark behind `NOUS_INTENTIONS_ENABLED` and `NOUS_CONTINUATION_ENABLED`.
- **Phase 0:** carry the reason (the Plan decision on subtasks, a DAG's original request) and carry the result (callbacks and DAG check nodes get the check's findings)
- **Phase 1:** intentions recorded, one row per spawn (migration 083)
- **Phase 2:** an enforcement substrate that gives internal-only lineages a narrowed tool set. Then a continuation store (claim, gate, fenced commit, lease, TTL, repair) and a continuation runner (turn, loop, owner push, wake pass). Then proposals and owner actions: `propose_action`, deterministic approval, Telegram buttons and REST. Then the owner's cancel, with no root that can hang (migrations 084, 085).
- **Phase 3:** proposal, question and active-intention cards on the companion; an Intentions dashboard with tree and metrics (`GET /dashboard/intentions`); continuation decisions graded from lineage signals for calibration
- **Lineage work:** a lineage shell with an allowlisted environment that reads only inside its workspace, and build and test commands (git reads, pytest, ruff, make)
- **Gate hardening:** approved-action status is reported truthfully; heartbeat triage may not act outward; subtask reports and continuation notes are checked against their tool log; a masked-failure heuristic unwraps `-c`/`eval` strings
- Quiet hours do not hold an owner push while the owner is chatting

### F098 — Result Inbox
Subtask and DAG results are routed to the conversation by a stable channel through one inbox table, claimed exactly once at pre-turn, and a result-memory writer keeps what they found (migrations 081, 082). Phases A and C land dark; Phase B was superseded by F099.

---

## 📏 Scoring and the Autonomy View

- **Task scores:** one deterministic score per finished background subtask, with count-only roll-ups for DAG runs and intention chains, in a `scoring` schema of its own (migration 087). They are written only by `python -m nous.observability.task_score_job`, which the new `nous-scorer` compose service runs every 15 minutes.
- **Scorer heartbeat** (migration 088), so a scorer that stopped is visible
- **Separate database roles** for the application, the scorer and the administrator (`scripts/ops/db_roles.sql`, [database roles reference](docs/reference/database-roles.md)), plus an owner gate on the scoring code in CI
- **Scorer v2–v5:**
  - a subtask's own node check can take a "done" away;
  - a node reset archives the attempt it discards, and the scorer reads it (migration 089);
  - a pull request Nous opened and the owner merged counts as verified, while DAG check nodes no longer do;
  - weekly owner spot-checks earn credit for agent-written checks of each kind (migration 090)
- **Autonomy view** on the dashboard: the autonomy inventory and scoreboard (`GET /dashboard/autonomy`), and a **Check and fix** panel listing the jobs being checked, judged, kept or stopped
- Heartbeat triage turns are local-only and may not spawn or re-arm work

---

## 📈 Learning From Experience

### F012.1 — Evidence-Gated Procedure Learning
A lesson gate in front of every new procedure: a cue, a lesson and evidence citing the inputs it came from, with `NO_ENTRY` preferred over an invented lesson. A lesson an existing procedure already teaches is not stored again, and a cluster needs two cited sources.

### Lessons From Recurring Jobs
- **Job lessons** *(opt-in, `NOUS_JOB_LESSONS_ENABLED`)*: bad runs of a recurring background job are contrasted with its good runs, and the lesson goes through the same gate. A lesson is kept only if later runs fail less.
- **Check and fix** *(opt-in, `NOUS_JOB_FIXES_ENABLED`)*: when 3 of a recurring job's latest 5 scored runs went wrong, a check run diagnoses it and may change the job's instructions. The change is judged on the runs that follow and is kept, or restored and reported to the owner.
- Procedures fixed recently get a grace period before scoring can skip them

### Strategy Cards (Reasoning Maps, Layer 1)
Lessons distilled from resolved decisions (migration 079), found by closeness to the query, held to the procedure floor, never blocking or replacing a skill of the same name. Off by default (`NOUS_STRATEGY_CARDS_ENABLED`).

### Decisions and Calibration
- Background turns may resolve decisions, but only as noise or superseded
- One `decision_reviewed` audit row per review; an automatic review never replaces a review
- **F058:** the stale confidence calibration factor retired (0.7627 → 1.0), with calibration provenance (migration 073) and an era split in the eval

---

## 🌐 F100 — Browser Task

`browser_task` is a separate agent loop on its own pinned model that drives headless Chromium (Playwright) and returns only a bounded text summary. Network access goes through an egress proxy that checks the allowlist and every resolved address, backed by a kernel-level filter. The image now ships Playwright and Chromium, and the agent runs under an init process. Off by default (`NOUS_BROWSER_TASK_ENABLED`).

---

## 📱 Companion

### F097 — Native Android Companion
An Android beta of the companion with server push, plus a toggle for the Telegram card ping now that push works.
- Agent-hosted companion images survive a rebuild
- Buttons look and respond like buttons; findings-card buttons give visible feedback, fully triaged cards close themselves, and there is a close button
- The companion goes live, and resets its backoff, only when the stream opens

---

## 🛡️ Reliability and Operations

- **Fault detector** *(opt-in)*: flags stalled sleep phases, error streaks, collapsing change ratios and failing retrieval canaries (migration 078)
- **Event-loop watchdog** (on by default): dumps every stack and exits on a stall
- `run_python`: the deadline tracer can no longer wedge the process, and a timed-out call leaves no process of its script behind
- The DAG orchestrator tick is decoupled from the heartbeat loop and survives a failed or cancelled tick; a shell command that timed out is really stopped
- Five background loops and the four maintenance loops survive a cancellation nobody sent them
- `NOUS_DB_LOCK_TIMEOUT_SECONDS` bounds a lock wait (off by default)
- The bot token and the model API key are kept out of the logs
- Background calls cache only the prefix every call shares; structured background calls work on models that reject a forced tool choice
- **Claude Haiku 5.5** at every Haiku call site, and the Haiku defaults move to it
- **Build:** ruff and make in the image, a persistent Claude Code config directory with pre-installed plugins, pytest-asyncio for lineage test runs, and a ruleset on the default branch

---

## 🔧 Fixes

- **Subtasks and DAGs:**
  - an inline subtask is run by its caller only;
  - a node whose launch could not be recorded is launched again;
  - a subtask cancelled mid-run keeps its token usage;
  - a terminal check node leaves no state behind;
  - `dag_create` accepts fix-node DAGs and reports every violation at once;
  - a final report with string list fields or a blank confidence no longer fails;
  - subtask confidence is fail-open
- **Tools:**
  - `bash` waits 120 s by default in background turns that can afford it, and a timeout says what to retry with;
  - a refusal from `write_file` names the allowed directories;
  - Telegram notifications say when they are truncated
- **Heartbeat:**
  - known false positives close at ingest with an expiry;
  - an expired question is recorded as unanswered, not as consent;
  - drift checks are residualized against sleep prunes;
  - the low-effectiveness procedure check needs enough scored activations;
  - promise scans skip subtask results and closed episodes
- **Memory:**
  - tier-1 facts are never cluster-consolidation members;
  - a greeting followed by a request is planned as the request;
  - keyword-leg hits are counted per leg, with an any-word fallback behind a flag (off after an A/B)

---

## 📊 By the Numbers

- **Python:** 231 modules, ~134,500 lines in `nous/` (+ ~15,600 in `nous_eval/`)
- **Tests:** 545 files, ~229,000 lines, 10,578 test functions
- **Dashboard + companion:** 143 Svelte/TS files, ~26,100 lines (+ ~7,700 test lines)
- **Surface:**
  - ~116 REST routes
  - 35 agent tools (new: `browser_task`)
  - 58 tables in four schemas (`brain`, `heart`, `nous_system`, `scoring`)
  - migrations through 090
- **Since v1.0.0:** 129 commits, 129 PRs, 685 files changed (+212,431 / −6,888)

---

## Upgrade Notes

- Migrations apply automatically on startup (073 → 090).
- `docker-compose.yml` adds a `nous-scorer` service that runs the scoring job every 15 minutes. Without `NOUS_SCORER_DB_USER` / `NOUS_SCORER_DB_PASSWORD` it uses the application's login. To keep the agent from writing its own scores, run `scripts/ops/db_roles.sql` once and set the role logins; see [database roles](docs/reference/database-roles.md).
- The image now ships Playwright with headless Chromium, ruff and make, and the agent runs under an init process (`init: true`).
- Haiku call sites default to `claude-haiku-5-5`.
- **Dark by default:**
  - `NOUS_INTENTIONS_ENABLED`, `NOUS_CONTINUATION_ENABLED`
  - `NOUS_RESULT_INBOX_ENABLED`, `NOUS_RESULT_MEMORY_ENABLED`
  - `NOUS_STRATEGY_CARDS_ENABLED`
  - `NOUS_FAULT_DETECTOR_ENABLED`
  - `NOUS_DAG_APPROVAL_NODES_ENABLED`, `NOUS_COMPENSATION_ENABLED`
  - `NOUS_EXECUTION_LEDGER_DETAIL_ENABLED`
  - `NOUS_BROWSER_TASK_ENABLED`
  - `NOUS_JOB_LESSONS_ENABLED`, `NOUS_JOB_FIXES_ENABLED`
  - `NOUS_CHECK_AUDIT_ENABLED`
- **On by default:** the undo journal, the event-loop watchdog, and the tool policy in `warn` mode.
- Flag defaults and rationale now live in [docs/reference/environment-variables.md](docs/reference/environment-variables.md) (moved out of `CLAUDE.md`).
- Deploy: `docker compose build && docker compose up -d`.
- `pyproject.toml` and `nous.__version__` now read `1.1.0`.

---

# v1.0.0 — Stable Version

**704 commits, 384 pull requests, 1,234 files changed since v0.2.0** (March 19 → September 5, 2026)

v0.1.0 was "The Thinking Agent" — decisions, deliberation, cognitive framing. v0.2.0 was "The Remembering Agent" — what to remember, how to recall it, how to forget. v1.0.0 is the **stable version**: the architecture is complete and running in production. Nous runs unattended — a heartbeat that watches and acts, durable multi-step DAGs that survive restarts, background subtasks and schedules — and shows its work in a companion app whose interfaces it composes itself. Underneath, memory stopped being assumed and started being **measured**: a retrieval evaluation harness, per-retrieval telemetry that attributes every dropped candidate to the gate that dropped it, and an audit trail for every sleep cycle.

---

## ✨ Key Features

- **Persistent memory** — episodic, semantic, procedural and working memory in one Postgres + pgvector database; verbatim episode chunks next to summaries; admission control before a fact is kept (F023); supersession and principled forgetting (F027); document and multimodal ingestion — PDFs, images, text files (F024, F069).
- **Decision intelligence** — every decision recorded with confidence and reasoning, reviewed for outcome, calibrated (Brier score, temperature scaling — F058), and guarded by CEL guardrails; `resolve_decision` closes the loop from inside a conversation.
- **The cognitive loop** — frame selection, intent-driven retrieval, token-budgeted context assembly, post-turn self-monitoring, end-of-session reflection and a nightly sleep cycle that consolidates, links and prunes — with an audit trail per cycle (F035.6).
- **Hybrid retrieval** — full-text + vector search fused by Reciprocal Rank Fusion (F025), graph-augmented recall with spreading activation (F022), MMR diversity (F030), optional cross-encoder reranking (F042) and query expansion (F050), all measured on a retrieval evaluation harness (F051).
- **Knowledge graph** — facts, decisions, episodes, procedures and chunks linked across types, densified during sleep (F040), with contradictions surfaced at recall time.
- **Proactive heartbeat** — scheduled checks (health, email, Drive, prompt-defined dynamic checks), a finding lifecycle with escalation and digests, self-tuning parameters, Telegram delivery (F034).
- **Orchestration** — background subtasks, cron and one-shot schedules, and multi-node DAGs with durable at-least-once result delivery, a wall-clock reaper and token accounting (F038, F087).
- **Skills and procedures** — `learn_skill` from URLs, files or inline markdown; K-line procedure learning from repeated successful decisions (F012); full skill bodies delivered at recall (F079, F081).
- **Execution integrity** — an execution ledger, action gating, claim verification (F026) and censor middleware that can run read-only checks before an action proceeds (F031, F078).
- **Companion app** — the agent renders structured, interactive UI instead of prose: approval gates, findings cards, and self-composed micro-apps with charts, metric cards, scorecards and tables that refresh live (F092–F096).
- **Interfaces** — REST API (~100 routes), MCP server, and a streaming Telegram bot with attachments and file delivery; multi-tier web search (Tavily → Exa → Brave, F033).
- **Observability** — a Svelte 5 dashboard: memory graph, decisions and calibration, retrieval telemetry with drop attribution (F091), consolidation audit, prompt-cache efficiency, execution ledger, heartbeat, DAGs, identity and user-profile editing.
- **Operations** — one `docker compose up`; 72 migrations applied automatically on startup; every behavior-changing capability behind a documented flag, shipped land-dark and flipped deliberately; prompt-cache optimization at ~88% hit rate in production (F036); 6,344 tests.

---

## 🖥️ Companion App & Micro-Apps

### F092 — A2UI Companion (Phases 0–4)
The agent renders structured, interactive UI instead of prose. A2UI v1.0 vendored; surfaces persisted with an outbox delta log and pushed over resumable SSE; a Svelte 5 renderer at `/companion`; every user action passes allowlist → nonce → CSRF → rate limit → censor gate → durable audit.
- **Phase 2:** `callAgentFunction` RPC, decision sweep, memory graph and DAG monitor surfaces
- **Phase 3 (F092.1):** ephemeral micro-apps — `compose_surface` builds a read-only, navigable app for any intent, with refine options and live refresh
- **Phase 4:** PWA install, multi-app switcher, per-app deep links, close-all
- **F092.2:** agent-bound actions — a tap becomes a background agent turn that recomposes the app in place (land-dark)
- **F095:** agent-authored data sources — the agent writes the script that produces an app's data, so any domain is live with no new code or env var (land-dark)
- **Activity indicator (#637):** live header stamp with elapsed time, progress rail, pressed control, section dimming; completion keyed to server-issued outbox revisions, never timestamps

### F093 + F094 — Design System & Visualization Vocabulary
Five closed themes, `Repeat` templates, section layouts, and hand-rolled SVG `Sparkline` / `LineChart` / `BarChart` with a `to_series` generalizer, gap-preserving downsampling and normative zero-basing for bars.

### F096 — Report Vocabulary
`MetricCard`, `ScoreCard`, `DeltaList`, `DataTable`, `ChipRow`; section captions, card grids, header notes, sparkline trendlines and focus windows — a "how are things going" report now renders as a live app instead of emailed HTML.

---

## 🫀 Proactive Autonomy

### F034 — Heartbeat (Phases 1–6)
A tick loop that runs checks (health, email, Google Drive, self-initiated), triages findings through a cognitive session, and pushes to Telegram.
- **F034.1** finding lifecycle — fingerprint dedup, state machine, escalation, daily digest, outcome signals
- **F034.2** intelligent checks — embedding search, LLM email classification, drive significance
- **F034.3** self-tuning — outcome-driven parameter adjustment with cross-cycle rollback and pinned params
- **F034.5** dynamic checks — prompt-driven checks created and managed in conversation
- **F034.6** `on_complete` callbacks with three-layer failure handling

### F038 — Unified DAG Orchestration
`DAGStore` + `DAGOrchestrator` + DAG tools + dashboard tab; node completion checks (F038.1); configurable node timeouts (F046); stall detection, per-frame concurrency caps, workspace safety, schedule continuation and a work-queue adapter (F064.x).

### F087 — DAG Durability Spine
Reaching terminal and being delivered are separate transitions: at-least-once result delivery across restarts (bus, agent-authored summary, Telegram), a wall-clock reaper for orphaned nodes, live token accounting, fail-loud wiring when the clock is not running.

### F090 — Callback Execution & Finished-DAG Visibility
Callback nodes execute as real subtasks (flag-gated); `dag_manage action=recent`; Phase-2 gate signals on the dashboard.

### Subtasks, Schedules & Sessions
Subtask hardening — schema, contract, dashboard (#421); **F049** session and memory lifecycle hygiene; **F048** background streaming with TCP keep-alive so long generations no longer drop.

---

## 🧠 Memory — Write Path

### F023 — Memory Admission Control
Five-dimension scoring gate (utility, confidence, novelty, recency, type prior) before a fact enters long-term memory, with shadow mode, persisted per-dimension scores and an admission dashboard.

### F027 — Supersession Detection & Principled Forgetting
Contradiction classification at learn time, supersession lineage, and a sleep-cycle contradiction-resolution phase using structured outputs.

### F084 / F085 / F086 — Write-Path Adjudication, Keyed Facts, Exemplars
- **F084:** dense documents route through enumerative extraction into atomic keyed facts; store-time key-conflict supersession
- **F085:** bidirectional entity indexing + canonical keys, a keyed retrieval leg, bounded iterative composition (R3v2)
- **F086:** parse-only exemplar extraction and a kNN exemplar leg for classification-shaped queries

All three land dark; acceptance is measured in an external harness before any flag flips.

### More Capture, Less Loss
- **F067** episode chunks — verbatim transcript chunks stored alongside lossy summaries, with parent-episode recall
- **F069** `ingest_document` — chunk and persist whole documents
- **F024** inbound multimodal attachments (Telegram + REST): images, PDFs (pypdf with a Claude transcription fallback), text files
- **F075** temporal extraction — date-anchored facts and an event-date recency resolver
- **F039** correction learning (MemAlign-inspired) — user corrections become stored principles
- **F047** actionability classification at learn time
- **S2** extraction input hardening — delimiters, a DATA/INSTRUCTION boundary, prompt-echo filter
- Memory-fidelity constants: transcript, lessons and summary bounds moved from hardcoded truncations to configurable, lossless capture

---

## 🔍 Memory — Retrieval

- **F025** Reciprocal Rank Fusion for hybrid search · **F030** MMR diversity re-ranking · **F042 / F043** cross-encoder reranking in recall and in sleep-cycle graph backfill · **F045** CE-aware cosine thresholds
- **F050** multi-query expansion via Haiku (dark-launch) · **F080** coherent ranking over a knowledge-only recall pool + §14 graph-primary procedure selection · **F079 / F081** procedure delivery with full skill bodies
- **F083** follow-up association — cross-session deictic references ("did that fix work?") resolved from memory
- **F070 / F070.1** chunk graph consolidation · **F071** cross-context dedup · R2 hybrid chunk search over `search_tsv` (land-dark)
- Spreading activation seeded by heart facts (fires on decision-less corpora), bounded activation scores, depth-1 parity option (C-S), Path-A cross-type expansion
- **F044** tinyHippo-Lite — synaptic tagging & capture over graph edges (telemetry-only)
- Pre-turn context: reliable fact injection (render depth, fact pin, supersession lineage, recall backstop), user-profile core/intent split, per-line identity dedup, demotion of superseded and noise decisions
- `recall_deep()` inside `run_python` now runs the real retrieval pipeline (it was a facts-only search)

---

## 🕸️ Graph

- **F040** graph densification — orphan backfill, reverse linking, per-relation thresholds, cluster discovery, density dashboard
- **F053** episode-graph erasure fixed (7,739 edges restored); co-mention / shared-entity associative linking; experiential co-occurrence edges; decision autolink backfill; orphan-edge sleep cleanup
- Edge-precision and orphan audits: the graph is measured rather than assumed — retrieval depends on edge existence, not edge weight

---

## 📏 Measurement & Evaluation

### F051 — Retrieval Evaluation Harness
Local-first evaluation on a separate Postgres image, per-source qrels, paired A/B with an F050 gate, persisted run history and a regression CLI; LongMemEval, LoCoMo and BEAM adapters; multi-turn replay; handler evals for summaries, dedup, admission and graph backfill.

### F091 — Retrieval Telemetry
Every candidate on all three retrieval paths (`recall_deep`, the per-turn context build, `run_python`) ends with a terminal disposition and the gate that assigned it; graph expansion is captured as seed → edge → neighbor; a retrieval dashboard shows drop attribution per retrieval.

### Also
- **F035.6** consolidation audit — a reviewable changelog of every sleep cycle
- **F058** confidence calibration (temperature scaling on decision write) and a `resolve_decision` tool that closes the calibration loop
- Cognitive-layer eval suite; a sleep-cycle health monitor that found three silently broken phases

---

## 🧭 Cognition & Context

- **F026** Execution Integrity — execution ledger, action gating, claim verification, change-aware duplicate detection
- **F024** Critic Agent Phase 0 (smart frame selector) · **F024-3b** self-modifying rubrics
- **F031** censor middleware with action payloads · **F078 / F078.1** censor system and a guarded `send_email` with a hot-reloadable allowlist
- **F036** prompt cache optimization — 3-tier system prompt, single breakpoint, stable tool set (prod cache hit rate ~88%)
- **F038** memory quality & context loading fixes; epistemic gate and recency resolver (flags OFF)
- Tool-input validation and salvage; every tool error path now flags `is_error`

---

## 🛠️ Runtime & Integrations

- **F033** multi-tier search routing (Tavily → Exa → Brave)
- Google Drive via service account, OAuth2 with auto-refresh, `send_file` to Telegram
- Structured-output compaction (fact ledger as a tool array), a compaction hallucination guard, restart-resilient active episodes
- Docker: non-root runner, GitHub CLI in the image; OS and Python packages exposed to the agent's environment section

---

## 📊 Dashboard

Dashboard v1 (vanilla JS, six views) shipped in March and was retired in June for **Dashboard v2** — a Svelte 5 SPA: graph (Cytoscape, centrality, cluster colouring, node detail), decisions, memory browser, calibration, activity, health, observability (event bus, causal traces, drift, context viewer), prompt cache, admission, execution ledger, heartbeat, DAG, density, retrieval, consolidation, and identity / user-profile editing. Mobile layout overhauled.

---

## 📊 By the Numbers

- **Python:** 171 modules, ~90,700 lines in `nous/` (+ ~15,000 in `nous_eval/`)
- **Tests:** 325 files, ~138,000 lines, 6,344 test functions
- **Dashboard + companion:** 135 Svelte/TS files, ~23,600 lines (+ ~6,300 test lines)
- **Surface:** ~100 REST routes, 34 agent tools, 37 ORM tables, migrations through 072
- **Since v0.2.0:** 704 commits, 384 PRs, 1,234 files changed (+423,892 / −4,143)

---

## Upgrade Notes

- Migrations apply automatically on startup (022 → 072).
- Every behavior-changing capability ships behind a flag; defaults are documented in `CLAUDE.md`. Land-dark features (F050, F084–F086, F092.2, F095, …) stay off until flipped deliberately.
- Deploy: `docker compose build && docker compose up -d` — rebuilds the dashboard bundle and restarts the agent.
- `pyproject.toml` and `nous.__version__` now read `1.0.0`.

---

## v0.2.0 — The Remembering Agent (2026-03-17)

Memory quality: graph-augmented recall (F022), K-Line learning (F012), skill discovery v2 (F011), context pruning and quality gates (F016/F017), tool output intelligence (F020), programmatic tool calling. Full notes: https://github.com/tfatykhov/nous/releases/tag/v0.2.0

## v0.1.0 — The Thinking Agent (2026-03-02)

Core architecture: Brain, Heart, Cognitive Layer, runtime (REST + MCP + Telegram), context engine, event bus. Full notes: https://github.com/tfatykhov/nous/releases/tag/v0.1.0
