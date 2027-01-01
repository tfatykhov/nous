# F122: A second person (own small Nous, group chat later)

**Status:** Accepted (owner, Dec 28 2026), design reviewed, being built. Replaces the version of Nov 30 2026, which kept one instance and put a visibility label on every memory. Nobody is added before the acceptance tests pass and the owner says go.

## 1. Goal

A second person, the **member**, can talk to Nous in a private Telegram chat. The member has their own memory. Nothing of the owner's reaches the member unless the owner approved that item. The owner does not see the member's chat inside Nous.

Not in this version: a group chat (section 7), more than one member, the companion app or a dashboard for the member.

## 2. Why a second instance

The first version was checked against main 402f35b1, 1,028 commits after the one it was written for.

- A fact does not record who said it, and an episode keeps only its first speaker.
- Sleep reflection, cluster consolidation, the profile card, entity profiles, the procedure learner, tool notes, the knowledge extractor and the graph jobs each read the memories of the whole agent together.
- Facts, episodes and decisions are read in many places. There is no single point where a label could be checked.

With labels, one place that forgets the check shows private data. With a database of its own, that place finds nothing to show.

Cost: two instances to install, nightly jobs that run twice, and a member's Nous that knows nothing about the household until something is shared.

## 3. The member's instance

- The same image and version as the owner's, as extra compose services behind a profile that is off by default.
- Its **own database** in the same Postgres server, and its own database login. That login cannot connect to the owner's database, and the owner's app login cannot connect to the member's.
- Its own volumes for the workspace and chat files. No volume, secret file, key folder or socket of the owner's instance is mounted.
- Its own Telegram bot. Only the member's Telegram id is allowed.
- Its own access to a model provider, with a monthly limit set at the provider.
- No published port and no dashboard. No route from its container to the owner's API, except the share path if the design needs one.
- Off: goals, teams, sandboxes, jobs, heartbeat checks of the owner's services, mail, the companion.
- Its identity text says whose assistant it is and that the owner runs it. It says openly that whoever runs the server could technically read stored data.

## 4. Tools

A setting names the only tools an instance may have. A tool that is not on the list is not registered, so no path can call it: not the chat, a schedule, a subtask, a script or a connected service. Empty means no restriction, so the owner's instance does not change. An unknown name of a built-in tool stops the start with a clear message. A tool of a connected service that is not there is only logged, so the chat works while the smart home is off.

The member's list:

- their own memory: remember, recall, correct
- web search and web pages
- reminders and schedules, delivered to the member's chat
- chosen smart home tools: lights, media, climate, speaker announcements, to-do lists; not configuration, locks, alarms or cameras

Everything else is refused, above all commands, scripts, files, database queries, mail, spending, trading, browser and computer control, settings, and connecting further services.

Limits: 10 active schedules, at least one hour between the runs of one schedule.

## 5. Sharing

- The owner says "share this with ..." or Nous proposes items. The owner sees the **exact text** that will be copied and approves it. Each item has its own yes; a list may be approved with single items taken out.
- A copy goes to a small list of its own in the member's instance, which the member's Nous sees in every prompt as shared by the owner. It is a new text, not a link: no source episode, no neighbours, no id of the owner's memory.
- The owner can see what was shared and take an item back. It is then gone from the list and from the next prompt. What was already said about it in a chat stays there, and so do memories made from that chat.
- Health, finances, trading, work, account data, credentials, security and anything the owner marked private are filtered out of proposals, in doubt left out. The filter may err; the owner's look at the exact text is the control. The owner can still share such an item by naming it.
- Nothing flows back to the owner's instance in this version.
- First list: Nous proposes items from memories that concern the member. No automatic rule moves anything.

## 6. Acceptance tests

1. **Separation:** the member's database login cannot connect to the owner's database, and the reverse. The member's container sees no volume, secret or socket of the owner's.
2. **Planted data:** made-up private facts, decisions, episodes and files in an owner instance never appear in the full prompt, a tool result or a reply of the member's instance, also after a night's jobs in both.
3. **Tools:** every registered tool of the full set that is not on the list is refused in chat, schedule and subtask.
4. **Bot:** a message from any other Telegram id gets no turn.
5. **Sharing:** only approved items arrive, with exactly the text shown. A refused item leaves nothing behind. A withdrawn item is gone from the next prompt.
6. **Owner's instance:** with the profile off and the list empty, nothing changes.
7. **Fresh start:** the instance starts on an empty database with no hand-made rows.

## 7. Later: group chat

Everything said in a group is read by both, so a group needs a memory of its own, not one of the two private ones. The likely shape is a third instance for the household. Decide after some weeks of use.

## 8. Steps

1. The tool list and a second instance that starts on an empty database, tried away from the live server.
2. Sharing with approval, list and take back.
3. Installation on the live server with a test account in place of the member.
4. The owner tests it as the member. The member gets access on the owner's word.

## 9. Decisions of the owner

- Nov 30 2026: the owner's chat does not see the member's chat. The member's tool limits are hard. Private, medical and other sensitive information is never shared by a rule. The member may have reminders and schedules.
- Dec 28 2026: a second instance instead of labels. The owner approves every shared item; this replaces "the member sees everything about them".
