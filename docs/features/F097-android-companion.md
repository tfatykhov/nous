# F097 — Native Android Companion (beta)

> **Status:** 🟢 Built, in beta; the chat (§7.6) is built and not yet released. Spec rev 2, 2026-09-27. Rev 1 was reviewed by a three-person team (protocol/server, Android platform, devil's advocate); every confirmed finding is folded in (§15).
> **Builds on:** [F092](F092-a2ui-companion.md), [F092.1](F092.1-ephemeral-micro-apps.md), [F092.2](F092.2-agent-actions.md), F092.4 (#637), [F093](F093-microapp-design-system.md), [F094](F094-visualization-vocabulary.md), [F096](F096-report-vocabulary.md).

## 1. Summary

A native Android app (Kotlin, Jetpack Compose) that renders the same A2UI surfaces as the web companion at `/companion`, plus **push notifications** via Firebase Cloud Messaging (FCM). Since 2026-12 it also has the **chat** with Nous, with those surfaces inside the replies (§7.6).

- The web companion keeps its production behaviour and remains the default.
- The native app is an **opt-in beta alternative** until it reaches rendering parity.
- **Access:** the app reaches Nous over the user's Tailscale tailnet (§5). The public web path is unchanged.
- **Not in scope:** offline-first rendering, iOS.

### 1.1 What changed since F092 Q2

F092 resolved Q2 as "PWA only for v1" and kept Telegram as the only push channel, arguing that a second channel splits notification state. The user has directed both reversals. The design answers the underlying objection structurally:

- **A push is a pointer to a surface, never a record.** When a surface leaves `live` by any path, the server sends a `dismiss` and the phone removes the notification (§6.4).
- **The phone reconciles against the server.** Every hydration cancels notifications for surfaces that are no longer live (§6.6), so a lost dismiss self-heals on the next open.
- **Duplicate alerts are accepted by default.** Telegram and push both fire (`NOUS_A2UI_TELEGRAM_NOTIFY_ENABLED` is `true`). With it `false`, the Telegram message of a pushed card is sent only when the push round accepted no message: no phone registered, no sign-in token at Google, or every send failed. FCM accepting a message still says nothing about delivery, which is why the default keeps both.
- **The cost of a second renderer is accepted and bounded:**
  - a prop-level coverage manifest enforced in the always-on CI (§8.3);
  - a visible "open in web" fallback (§8.2).

## 2. Review of the current approach (2026-09-27)

1. **One notification choke point.** Every companion ping goes through `SurfaceService._notify_telegram` (`nous/a2ui/service.py:1395`), scheduled at `service.py:633` after commit, when `created && should_notify` (priority ≥ 1 or explicit `notify`).
2. **Every end of life is a `live → resolved|expired` write, made by three writers:**
   - `resolve()` (`:881`), which also covers `close` (`:923`), `close_by_dedup_key`, cap eviction (`:877`) and action-driven resolution;
   - `expire_sweep`'s bulk `UPDATE … RETURNING` (`:1078-1087`);
   - `invalidate_heartbeat_surfaces`'s bulk `UPDATE … RETURNING` (`:1165-1172`).

   Dedup replacement emits `deleteSurface`+`createSurface` (`:504-518`) but is **not** an end of life: the row stays `live`, and `created` is false.
3. **The hard parts are rules, not lines.** The web renderer is 2,901 core lines plus 5,113 across 37 adapters. The invariants are listed in §3.2.
4. **Golden inputs exist:**
   - `tests/fixtures/a2ui/examples/*.json` holds **43** upstream conformance examples;
   - `dashboard-app/src/companion/catalog/__fixtures__/f096-report-app.json` is a whole report app, CI-locked to its Python builder (`tests/test_a2ui_report.py:466-474`).
5. **Graph layouts are not modules.** The MemoryGraph radial and DagGraph wave layouts live inline in `$derived` blocks inside `MemoryGraphView.svelte` and `DagGraphView.svelte`, and have no tests. Porting them is extraction, not translation (§8.5).
6. **Drift from the docs:**
   - there are six themes, not five (`compose.py:47-57`), and each declares **24** CSS custom properties (since the dashboard redesign, PR 6: seven themes, `nous-dark` added, and more tokens per theme; see `companion.css`);
   - `/a2ui/message` (F092 §5.1) was never built;
   - F092 §10.7's per-connection session check is not implemented in `a2ui_stream` (`rest.py:3044-3072`);
   - web push was deliberately absent (`companion-sw.js:16-18`).
7. **`updated_at` is load-bearing.** It has no ORM `onupdate` (`models.py:1340-1342`), and it drives both `_assert_same_epoch` (`actions.py:1389`) and cap-eviction order (`service.py:855-869`). Push code must never write it (§6.4).

## 3. Client contract

### 3.1 Endpoints

| Method | Path | Shape |
|---|---|---|
| GET | `/a2ui/surfaces` | Index `{latest_seq, surfaces:[{surface_id, kind, origin, title, priority, created_at, updated_at}]}`. Never carries nonces. |
| GET | `/a2ui/surfaces/{id}` | One `createSurface` envelope + header `X-A2UI-Upto-Seq`. |
| GET | `/a2ui/stream?since=N` | SSE: `event: a2ui` (`id:` = outbox seq), `event: control` `{"type":"resync"}` (no `id:`), `: keepalive` comments every 15 s of silence. |
| POST | `/a2ui/action` | `{version:"v1.0", action:{name, surfaceId, sourceComponentId, timestamp, context, metadata:{extensions:{com_nous_nonce}}}, a2uiRendererDataModel:{version:"v1.0", surfaces:{<id>: model}}}`. The nonce sits **inside** `action`. |
| POST | `/a2ui/call` | `{version:"v1.0", callAgentFunction:{surfaceId, functionCallId (non-empty), callFunction:{call, args}}, metadata:{extensions:{com_nous_nonce}}}`. The nonce sits at the **top level** (`actions.py:177`, `transport.ts:241-249`). The response body is `{version, agentFunctionResponse:{functionCallId, value \| error}}`. |

Both POSTs require `Content-Type: application/json` (415 otherwise). Push endpoints are in §6.3.

### 3.2 Sync, render and shell rules (ported exactly)

**Sync**
- **R1 — Hydration-first cycle** (`transport.ts:84-165`). In order:
  1. Fetch the index.
  2. Prune surfaces the index omits.
  3. Apply every snapshot as `createSurface`, bypassing dedupe, and record its `X-A2UI-Upto-Seq`.
  4. Set the delivered floor to `latest_seq`.
  5. Open the stream with `?since=` that floor.

  A snapshot 404 aborts the whole cycle into backoff (`transport.ts:107`).
- **R2 — Never auto-resume.** The app uses its own SSE reader over OkHttp, never a library with automatic reconnect, and never sends `Last-Event-ID`: the server prefers that header over `since` (`rest.py:3052`), and a highest-seen id is not a contiguous floor. Any stream error, EOF or read timeout reruns R1 with exponential backoff capped at 30 s (`transport.ts:138-162`). A stream error rehydrates **without** resetting the dedupe cursors (`transport.ts:138-155` vs `167-173`).
- **R3 — Membership dedupe** with a contiguous-prefix floor, never a max watermark (`store.svelte.ts:80-107`).
- **R4 — Per-surface snapshot watermark.** An envelope at or below `upto` is not reapplied. It is still **marked seen** first, so it counts as delivered (`store.svelte.ts:135-143`).
- **R5 — `control/resync`** drops surfaces and cursors and reruns R1. It **preserves** in-flight activity records (`activity`, `doneAt`, `tappedAt`, `stampSeen`; `store.svelte.ts:362-375`).
- **R6 — Nonce** comes only from `createSurface.metadata.extensions.com_nous_nonce`. It rotates on dedup replacement, not on refine.
- **R7 — Model updates.** `updateComponents` merges by id and never deletes. For `updateDataModel`:
  - a missing, empty or `/` path replaces the whole model;
  - otherwise it is an RFC 6901 upsert, and `null` deletes;
  - unescape `~1` before `~0` (`pointer.ts:15`);
  - missing intermediates become an array when the next token is numeric, otherwise an object. That is a local convention shared with `service.py::_pointer_set`, not RFC 6901.

**Interaction**
- **R8 — Actions never throw.** `{error:{code,message}}` renders inline.
- **R9 — Two activity holds (F092.4).**
  - *Model hold:* a 200 from `app.refresh` / `app.refine` holds until the **exact** returned outbox seq is applied, or a snapshot watermark covers it, bounded at 10 s (`activity.ts:72-124`).
  - *Stamp hold:* `app.act` holds until `stampSeen` changes from its value when the record began, or the footer's own timeout expires (`store.svelte.ts:295-305`).
  - `/meta/pendingAction` staleness comes from the stamp's `timeout_s`.
- **R10 — Freshness.** Read `AppHeader.staleAfterS`; 3600 is only the fallback. Timestamps are parsed with `OffsetDateTime`, which accepts both `Z` and `+00:00`, because production emits `+00:00` (`compose.py:312`) and `Instant.parse` rejects offsets on older Android runtimes. On Android the label reads "Updated Dec 22 14:02", in the phone's own time, and once the content is stale it adds the age: "Updated Dec 20 18:30, 2 days ago". The days are counted by the phone's own date. The web writes "composed 14:02 UTC · 5m ago".
- **R11 — Walker.** Cycle guard by ancestor list, depth cap 64. Unknown, dangling, cycle and depth nodes render inert placeholders and never throw (`Renderer.svelte`).
- **R12 — Templates.** `ChildList {componentId, path}` expands once per array item with a scope. The truncation marker `{_truncated, omitted}` becomes a footer note (`Children.svelte`, `functions.ts:41-70`).
- **R13 — Buttons.**
  - `event` goes to `/a2ui/action`;
  - `functionCall` resolves locally through the basic function table, never the agent RPC;
  - `openUrl` is allowlisted to `https?:` and `mailto:`.
- **R14 — Unknown enum values fall back** to the web default (for example, an unknown `Section.layout` renders as `stack`; `theme.test.ts:81`).

**Shell**
- **R15 — Titles and close-all.**
  - Chip and list titles are never evaluated through effectful functions or `formatString` (`Companion.svelte:85-148`).
  - Close-all closes only the set the user saw. The web asks with a second tap within 4 s (`Companion.svelte:222-246`), the app in a dialog.
- **R16 — Surface screen.**
  - It never navigates away on `deleteSurface`, because replacement arrives as delete + create for the same id.
  - A surface absent after hydration says so. The web: "Surface not found — it may have resolved or expired" (`Companion.svelte:313`). The app: "This card is no longer live", "It was answered or closed, or it has expired."
  - A card answered on this device stays, with the answer, until the owner leaves the screen or the app. The answer is kept in memory only.
- **R17 — Warm resume.** On `ON_START` the store is marked *resyncing*, and actions are disabled until R1 completes. A process that survived in the background must not present old state as current.

**Formatting parity** (JS semantics are the reference)
- Figures use `Locale.ROOT`.
- `toFixed(n)` is emulated with `BigDecimal(double)` and `HALF_UP`, the double's exact binary value, so `1.005 → "1.00"` as in V8.
- Integral doubles print without `.0`.
- A documented coercion helper reproduces `Number("") === 0` for the `numeric` check.
- `Intl.PluralRules` / `NumberFormat` / `DateTimeFormat`-backed functions go through a `Formatter` interface: `:app` implements it with `android.icu`, and JVM tests use a documented stand-in.
- Regex checks use `java.util.regex`. Dialect differences from JS are accepted and listed in the coverage manifest.

## 4. Architecture

```
Nous
  push_built (INSERT txn sets push_notified_at when notifying) ─► after commit:
      ├─► Telegram leg (unchanged)
      └─► PushService.notify ─► FCM HTTP v1 (concurrent fan-out, one overall timeout)
  resolve() │ expire_sweep │ invalidate_heartbeat_surfaces  (after commit, if push_notified_at)
      └─► PushService.dismiss ─► FCM (NORMAL)
Android (android/)
  :core  pure Kotlin/JVM — envelopes, SSE parser, SyncEngine (R1–R5), SurfaceStore (R3/R4/R7),
         JSON Pointer, binding + function table, walker (R11/R12/R14), markdown-lite,
         chart/figure/graph geometry, activity/freshness (R9/R10), the chat (§7.6)
  :app   Compose UI, catalog renderers, OkHttp transport, FCM service, token Worker, settings
```

**Split rule:** what to show lives in `:core`, tested on the plain JVM without an Android SDK. How it looks, plus the Android plumbing, lives in `:app`, which needs one (§11).

## 5. Access — Tailscale (decided by the user, 2026-09-27)

The web companion keeps its public path (Traefik + oauth2-proxy with Google sign-in, unchanged). The native app reaches Nous over the user's **tailnet**:

- **Server.** Tailscale runs on the Nous host, and `tailscale serve` publishes HTTPS on `https://<host>.<tailnet>.ts.net`, proxying to the local Nous port (`127.0.0.1:8383` on prod). MagicDNS and HTTPS certificates must be enabled. There is no Traefik change, no public exposure for the app, and no Nous auth code.
- **Who can connect** is set by tailnet membership plus the tailnet ACL. Whether a call must also carry proof (the owner's or the proxy's secret, or a paired phone's token) is the setting `NOUS_COMPANION_PROOF_REQUIRED`.
- **Phone.** Tailscale's app-based split tunneling (v1.96.2+ has *include* mode) can restrict the VPN to Nous Companion. Only tailnet-addressed traffic uses the tunnel unless an exit node is selected.
- **App.** One base URL and, once the phone is paired (§7.5), a device token sent only to that address's origin.
  - Release builds allow **HTTPS only**.
  - Debug builds allow cleartext through a debug-only network security config, for `http://10.0.2.2:8000` (emulator → local Nous).
  - The manifest declares `ACCESS_LOCAL_NETWORK` (enforced on Android 17+ at targetSdk 37). The Connect screen requests it before the first request when the base-URL host resolves to a private, link-local, CGNAT (`100.64/10`) or `.local` address. When Nous does not answer while it is denied, the screen adds: "Android also does not let the app use your local network yet: allow it in Android's settings for Nous." Whether Android classifies Tailscale's `100.x` addresses as local is on the device checklist (§10.6).
- **Push is independent of the tunnel.** Nous calls FCM outbound; the phone receives through Google Play services.
- **Limitation:** the app works only while the phone is on the tailnet. Pushes still arrive; tapping one shows "offline" until Tailscale is up.
- **Exposure note:** the `ts.net` address exposes the whole Nous API to tailnet devices. That is the same exposure the LAN port `:8383` already has.

## 6. Push notifications

### 6.1 Channel and token minting

- FCM HTTP v1 with **data-only** messages, so the app owns display and dismissal.
- OAuth access tokens come from the service-account file via `google-auth` (already a dependency). Minting uses the synchronous transport, so it runs in `asyncio.to_thread`, single-flight under an `asyncio.Lock`, and is cached until shortly before expiry. The loop-stall watchdog exists because of this class of blocking call.
- `PushService` is constructed before the first expiry sweep in `main.py`, because the startup sweep can send dismisses.

### 6.2 Runtime Firebase config (one generic APK; the repo is public)

- **Server mapping.** The server reads the console's `google-services.json` and selects the client whose `android_client_info.package_name == NOUS_A2UI_ANDROID_PACKAGE`:
  - `project_info.project_id` → `project_id`
  - `client_info.mobilesdk_app_id` → `application_id`
  - `api_key[0].current_key` → `api_key`
  - `project_info.project_number` → `sender_id`
- **Server validation.** Before serving `GET /a2ui/push/config`: non-empty project id, app id containing `:`, API key matching `^A[\w-]{38}$`, numeric sender id. On any failure the endpoint returns `{enabled:false, reason}`.
- **The app re-validates** with the same checks before caching or initialising. Malformed options make Firebase Installations throw on FCM's sync thread at every process start.
- **Cache.** A small file in `noBackupFilesDir`, read synchronously in `Application.onCreate` (never `runBlocking` over DataStore).
- **Initialisation.** `FirebaseApp.initializeApp(ctx, options)`, guarded by `FirebaseApp.getApps(ctx).isEmpty()`.
  - The manifest removes `FirebaseInitProvider` (`tools:node="remove"`) and sets `firebase_messaging_auto_init_enabled=false`.
  - The only token fetch is the registration Worker, under try/catch.
  - `Application.onCreate` runs before any service or receiver, so a cold start triggered by an FCM message finds the default app.
- **Changing Firebase projects** takes effect on the next process start; no mismatch UI.
- **No config before first open.** Until the app has been opened once after install it has no Firebase config, so no token and no pushes.
- **API key restriction.** If the Firebase API key carries an Android-app restriction, register the SHA-1 of the beta signing key (§11).

### 6.3 Endpoints and storage

| Method | Path | Body / result |
|---|---|---|
| GET | `/a2ui/push/config` | §6.2 |
| PUT | `/a2ui/push/tokens` | `{installation_id, fcm_token, name, app_version, notifications_enabled}`. Upserts; `fcm_token` is required. |
| DELETE | `/a2ui/push/tokens/{installation_id}` | The only way to deregister. |
| GET | `/a2ui/push/installations` | List for the operator: name, platform, app version, notifications flag, created/updated times, last error. Never the token. |
| POST | `/a2ui/push/test` | `{installation_id}`. Sends a test push; rate-limited by the existing a2ui limiter. |

- **`installation_id`** is a random UUID generated once per install, stored in `noBackupFilesDir`. It is not a credential.
- **Migration `077_a2ui_push.sql`:**
  - creates `nous_system.a2ui_push_installations` with PK `(agent_id, installation_id)` and columns `name`, `platform`, `fcm_token`, `app_version`, `notifications_enabled`, `created_at`, `updated_at`, `last_error`;
  - adds `push_notified_at TIMESTAMPTZ NULL` to `nous_system.a2ui_surfaces`.
- **Bounds (not access control):**
  - at most `NOUS_A2UI_PUSH_MAX_INSTALLATIONS` (10) installations that hold a push token per agent (a row with a cleared token does not count); a new id beyond the cap gets 409;
  - `name` is at most 40 characters and `app_version` at most 32, with control characters stripped;
  - the first registration of a new `installation_id` sends a Telegram tripwire: "New companion push installation: <name>".

### 6.4 Messages and lifecycle

All data values are strings. `v:"1"`, and `android.restricted_package_name` = the package.

| type | Fields | FCM priority / TTL | Sent when |
|---|---|---|---|
| `surface` | `surface_id, title, body, priority, kind, expires_at?`; `title` is always "Nous needs an answer" and `body` is empty | HIGH; TTL = `clamp(expires_at − now, 60 s, 24 h)`, else 24 h | the Telegram condition (`created && should_notify`) |
| `dismiss` | `surface_id` | NORMAL; TTL 28 d | after commit of a terminal transition of a row whose `push_notified_at` is set |
| `test` | `title, body` | HIGH; 1 h | `POST /a2ui/push/test` |

**Intent flag, not acceptance flag.**
- `push_notified_at` is written **in the INSERT transaction** of `push_built` when `created && should_notify` and push is configured. It is never written by a later UPDATE, so `updated_at` is untouched and there is no window in which a fast resolve sees NULL.
- A dismiss sent to a phone that never got the notification is a harmless cancel.
- *Rejected:* stamping after FCM accepts. That leaves permanent notifications for cards resolved during the send; the DAG approval path closes cards within milliseconds (`orchestrator.py:3006-3008`).

**Dismiss sites** (exactly three, each scheduled after commit):
1. `resolve()`;
2. `expire_sweep`'s claim loop (its `RETURNING` gains `push_notified_at`);
3. `invalidate_heartbeat_surfaces` (its `RETURNING` gains `push_notified_at`).

Dedup replacement never dismisses.

**Recipients and errors:**
- Installations with a token **and** `notifications_enabled`. FCM deprioritises apps whose notifications are denied.
- Sends fan out concurrently (`asyncio.gather`) under one overall `NOUS_A2UI_PUSH_TIMEOUT_SECONDS`. "Sent" means **accepted by FCM**; the server cannot observe delivery.
- The token is cleared and `last_error` recorded on `UNREGISTERED`, on `SENDER_ID_MISMATCH`, and on `INVALID_ARGUMENT` **only** when the structured `BadRequest.fieldViolations` names `message.token`. A send that ended in a network error, a timeout or a 5xx, and a failed sign-in token, get one more try ten seconds later; a 429 and any other error do not. `_send` and `notify_surface` return how many messages FCM accepted, which decides the Telegram message above.
- Title and body are fixed words, the same for every card. The payload is checked against FCM's 4,096-byte data limit, which only an unusually long surface id could reach.

### 6.5 Delivery policy

Telegram and FCM both fire by default; `NOUS_A2UI_TELEGRAM_NOTIFY_ENABLED=false` turns the Telegram message into the follow-up described in the first section: sent once, after the push round, when no message was accepted. A caller's `telegram_ping=False` and a card with `notify` false get none. Delivery to the phone is not observable, so a device **ack** is not part of this rule.

### 6.6 Android handling

- **App in the foreground** (`ProcessLifecycleOwner` STARTED): priority 0 and 1 post no system notification, because the live UI already shows the surface. Priority 2 and above always posts one: the app may have no connection, or have just been left.
- **`surface`:** ignored if tombstoned, or if the same message came within the last minute. Otherwise `notify(tag = surface_id, id = 1)`:
  - on versioned channels `approvals_v1` (priority 2 and above, high), `updates_v1` (1, default, shown as "Cards"), `general_v1` (0, low), and for Updates (§7.6) `results_v1` ("Warnings and results", default) and `reports_v1` ("Reports", low), for an answer in the chat (§7.6) `answers_v1` ("Answers in the chat", default);
  - with `setTimeoutAfter(expires_at − now)` when present;
  - the tap is an **explicit** `PendingIntent` to `MainActivity` (`FLAG_IMMUTABLE`), whose data URI `nouscompanion://s/<id>` makes each intent distinct and names the person where there are several (§7.7). Of this scheme only `nouscompanion://connect` is offered to other apps.
  - `MainActivity` is `singleTop` and handles `onNewIntent`.
- **`dismiss`:** `cancel(surface_id, 1)`, then add a tombstone (persisted, 48 h, at most 500 ids).
- **Reconcile** on every R1 hydration: cancel every active notification whose tag is not in the live index and that was posted before that reload began. Also on the next foreground after `onDeletedMessages()`.
- **Tapping a surface that is no longer live** shows R16's "no longer live" state; with no connection, the not-connected page. Opening a card never cancels its notification: an answer that Nous has taken, a dismiss, the reconcile or the timeout does, and below priority 2 the tap itself.
- The SSE `deleteSurface` event **never** cancels a notification (replacement arrives as delete + create).
- **Token Worker:** `enqueueUniqueWork("push-token", REPLACE)`.
  - It reads `FirebaseMessaging.token` itself, is a no-op without valid cached options, and sends `notifications_enabled` (`areNotificationsEnabled()` only; Android itself blocks a channel that is turned off).
  - It runs on every app start, on resume, and from `onNewToken`. Failures show in Settings, under "Connection details".
- **Permissions.** `POST_NOTIFICATIONS` is requested at first run; after two denials, Settings deep-links to `ACTION_APP_NOTIFICATION_SETTINGS`.
- **When approvals do not alert,** the Cards screen and Settings say why: Android blocks or silences them, Nous cannot send any, or the phone is not paired. In the first case both lead to Android's notification settings; in the second, Settings has "Check again".
- **No Google Play services:** no token comes, Settings says that Nous cannot send notifications right now, and the app works in the foreground.

### 6.7 Settings (server)

| Variable | Default | Meaning |
|---|---|---|
| `NOUS_A2UI_PUSH_ENABLED` | `true` | Kill switch; inert until both files are configured |
| `NOUS_A2UI_FCM_SERVICE_ACCOUNT_FILE` | `""` | Service-account JSON path inside the container |
| `NOUS_A2UI_FCM_GOOGLE_SERVICES_FILE` | `""` | Firebase `google-services.json` path inside the container |
| `NOUS_A2UI_ANDROID_PACKAGE` | `us.fatykhov.nous.companion` | Must equal the app's `applicationId` |
| `NOUS_A2UI_PUSH_TIMEOUT_SECONDS` | `10` | Overall fan-out bound |
| `NOUS_A2UI_PUSH_MAX_INSTALLATIONS` | `10` | Registration cap per agent (rows with a push token) |

Each gets a `docker-compose.yml` line with a real default, plus a read-only volume mount for the two files. Operator note: prod's compose file is separate and larger; add the lines there by hand and never copy the repo file over it.

## 7. Android app

### 7.1 Build

| Item | Pin |
|---|---|
| Gradle wrapper | 9.7.1 |
| AGP | 9.3.3 (built-in Kotlin: do **not** apply `org.jetbrains.kotlin.android`) |
| Kotlin (KGP, compose + serialization plugins) | 2.4.20, raised through the root `buildscript` classpath; all plugins declared at root with `apply false` |
| compileSdk / targetSdk / minSdk | 37 / 37 / 26 |
| Compose BOM / Firebase BoM | 2026.09.00 / 34.19.0 |
| OkHttp / kotlinx-serialization / coroutines | 5.5.0 / 1.11.0 / 1.11.0 |
| WorkManager / DataStore / lifecycle-process | 2.12.0 / 1.2.1 / 2.11.0 |
| Robolectric / JUnit | 4.17 / 4.13.2 |
| JDK | CI Temurin 21 (Robolectric at SDK 37 needs 21); locally 25 (`:core` only); bytecode 17 |

- **`:core`** pins `sourceCompatibility`, `targetCompatibility` and `jvmTarget` to 17 with no toolchain, so JDK 25 compiles it.
- **`settings.gradle.kts`** includes `:app` only when an SDK is found:
  - `local.properties` `sdk.dir`, then `ANDROID_HOME`, then `ANDROID_SDK_ROOT`;
  - the `-Pnous.includeApp` property overrides the check;
  - otherwise it logs "No Android SDK: :app excluded".
- **Test tasks** in both modules:
  - set `nous.repoRoot=../..` (relative, so the build cache is machine-independent);
  - declare the catalogs and `tests/fixtures/a2ui` (`:core` also the F096 fixture, `:app` the coverage manifest) as `inputs` with `PathSensitivity.RELATIVE`, so a catalog-only change can never leave a test UP-TO-DATE;
  - `maxHeapSize = 2g`, `org.gradle.jvmargs=-Xmx4g`, `isIncludeAndroidResources = true`.
- **`isMinifyEnabled = false`** for the beta.

### 7.2 Screens

Every screen has a bar at the top with a title and, after Connect and Pair, the state of the connection in a word. The chat, the list of cards and Settings have a second bar at the bottom that leads from one to the other. [DESIGN.md](../../DESIGN.md), section "Android app", describes the look.

1. **Connect** — base URL (the tailnet `ts.net` URL) and device name. Only the scheme, host and port of an address are kept. The local-network permission is requested when needed (§5), then the notification permission. A failure suggests checking Tailscale, or says that the certificate was not accepted. A plain http address is named at the field while it is typed.
2. **Pair** — the code from the dashboard (§7.5). It follows Connect, and no button goes past it. "Pair this device" opens it too, wherever Nous refuses the phone and in Settings. Back returns to the screen before.
3. **Cards** (`InboxScreen`) — up to four groups. "Needs you" has every surface of priority 2 and above, and of priority 1 when it is neither a micro-app nor a page, drawn whole with its buttons; the bar at the bottom shows how many there are. While the list is open, such a card keeps its place and a new one comes last. "Pages" has the pages that Nous made (§7.8), each drawn whole; they ask nothing. "Also from Nous" has the other cards and "Apps" the micro-apps, as rows with the time of the last update, or the small sign and "Nous is working"; with two or more apps, "Apps" also has "Close all" (R15). When approvals do not alert, a line says why (§6.6).
4. **Open card** (`SurfaceScreen`) — the renderer, following R16. The bar has "Back", the name of a micro-app ("Card" for any other surface), and the time of its last update. While Nous works on the card, a bar at the card's end stays in view and says what was asked for, the step (from `cardStep`, [F092.2](F092.2-agent-actions.md#live-card-steps)) and the time; then "Updated" for four seconds, or why nothing came, until "Close" or the next action. A plain button shows it only after a second, and it ends with Nous's own answer, because the card has not changed. `SurfaceStore.work` is the one rule for the bar, the rows and the spoken words. A card inside a reply has the bar at its end too, and an app there shows the small sign at its title. When Nous wrote every figure of a micro-app itself, one line at its top says "Figures from Nous, not from a data source"; when that is so for some sections only, the line stands under their titles (the web marks each with "model-supplied"). A micro-app ends with its actions, "Refresh" and "Close for good", which asks first.
5. **Settings** — this device (name, address, whether it may answer cards and chat), "People" (§7.7), notifications with "Send a test", "Appearance" (same as device, light or dark), "Screen" (§7.6), "Help" with "Connection details" (last problem, reconnects, last seq, installation, push status, registration, and the last crash, which stays on the phone until the owner presses "Send"), "Web companion", "Licences" and the version, and last "Remove this device". Where two groups have room beside each other, the device and what removes it stand at the right.
6. **Chat** (`ChatScreen`) — where the app opens (§7.6): the messages, the field with its one button, and "Earlier" and "New chat" in the bar. A card opened from a reply leads back to it.
7. **Earlier** (`EarlierScreen`, `ConversationScreen`) — the conversations before the current one, for reading (§7.6). In a wide window the list and the conversation stand side by side, on a phone one at a time.

In all of them a card behaves the same:

- **A button rests for half a second** after it moved without the reader scrolling (for example because a reply above it grew), after its words or its card changed, and after the card stream came back. A press in that time sends nothing and says "This card just moved or changed. Check it and press again."
- **What a person typed or ticked in a card comes back** when the card is loaded again, for example after a look at another app: only on the same card (same nonce), only where the server left the field as it was, and for ten minutes after the last key. It is held in memory only, never for an obscured field, and it is forgotten once Nous has taken a press on that card.

### 7.3 Lifecycle and networking

- The SSE stream runs only in the foreground. It disconnects on `ON_STOP` with no extra grace: `ProcessLifecycleOwner` already debounces by 700 ms, and a longer timer would race the Android 14+ cached-apps freezer.
- On `ON_START`: R17, then R1.
- **OkHttp clients:**
  - *stream:* `readTimeout` 45 s (3× the 15 s keepalive, which doubles as the watchdog), `callTimeout` 0;
  - *`/a2ui/call`:* `readTimeout` 200 s, since `app.refine` can run up to three 60 s compose rounds;
  - *a read of the chat that waits for news* (§7.6): `readTimeout` 30 s, since the server answers it after 22 s at the latest;
  - *other REST:* 15 s.
- A `ConnectivityManager.NetworkCallback` (`onLost` / `onAvailable`) cancels the stream call, so R2 reconnects immediately on a network switch. The chat, when it is on screen, reads anew.

### 7.4 Manifest and storage

- **Permissions:** `INTERNET`, `POST_NOTIFICATIONS`, `ACCESS_LOCAL_NETWORK`.
- **Messaging service:** `exported="false"` with the `MESSAGING_EVENT` filter. Plus the `FirebaseInitProvider` removal and auto-init meta-data from §6.2.
- **Network security:** the release config has no cleartext; the debug config permits cleartext.
- **Backup:** `allowBackup="false"` plus `dataExtractionRules` excluding both `<cloud-backup>` and `<device-transfer>`. The settings, the options cache, `installation_id`, the pairing in `device.properties` and the chat's draft and unsent messages in `chat.json` also live in `noBackupFilesDir`; the tombstones and the record of the last crash do not. Otherwise a restore clones `installation_id` onto a second phone, and the two overwrite each other's token.
- **UI:** edge-to-edge (enforced from targetSdk 35): the bar at the top lies under the status bar, and `Page`, the scrolling part of every screen, keeps clear of the navigation bar, the keyboard and a cutout; predictive back.

### 7.5 Pairing

- **Pair.** On the Pair screen the owner types the code the dashboard shows (any case, with or without the dash). The app posts it with its `installation_id` and device name to `POST /a2ui/devices/redeem` and stores the returned token. Each failure has its own sentence: a code that is not valid, too many tries (from `Retry-After`), ten devices paired already (409), no connection, a server without the route ("This server does not support pairing yet."), an address that is not https or cannot be parsed. Pairing and removing run on the app's scope, so leaving the screen or turning the phone does not stop them halfway; the screen shows the result when it comes back.
- **Storage.** `device.properties` in `noBackupFilesDir` holds the token encrypted with AES-256-GCM under an Android Keystore key (`nous_device_token_v1`, made inside the Keystore, not exportable by app code), the origin it was paired with, the device name and the server's `public_base_url`. It keeps the token off the disk in plain text, out of backups and away from other apps; code running in the app's own process, or a rooted phone, can still use it. On a debuggable build someone with USB debugging can also use the token, and that build trusts user-installed certificate authorities; the release build does neither. A Keystore failure reads as not paired. Before pairing the app tries a seal; a key that fails is replaced once, and if that fails too, pairing does not start and nothing is sent.
- **Where the token goes.** `X-Nous-Device-Token` on every call to the paired origin (scheme, host, port) and nowhere else: a network interceptor adds it only to a call's own request (never a redirect's follow-up), and no client follows redirects. Only over https, except `http://10.0.2.2` and `http://localhost` on a debuggable build (the emulator). The paired origin and each request's origin come from one parser (OkHttp's). A changed server address is not paired until it is paired itself. On a build that does not permit clear text, an `http://` address is refused on Connect, and one that is configured already is named as the problem on the Cards screen and in Settings: "This app needs the https address of Nous."
- **Refusals.** `DEVICE_TOKEN_REJECTED` on any call forgets the token ("This device is no longer paired. Pair it again with a new code from the dashboard."). A hydration read refused with `OWNER_PROOF_REQUIRED` or `DEVICE_TOKEN_REJECTED` stops the sync loop, and the Cards screen or the open card says so and offers "Pair this device"; a refused tap says "Pair this device to use this button." and offers the way there, and the loop goes on unless the token was rejected. Nothing jumps to the Pair screen by itself. The push token worker stops on an answer a retry cannot change (a 3xx, or a 4xx other than 404, 408 and 429), and Settings shows why.
- **Remove this device** (asks first): delete the chat on this device (§7.6), then this installation's push registration while the token still works, then `POST /a2ui/devices/unpair`, then forget the token, the address and every setting, each call bounded to 5 s. When Nous did not confirm that it revoked the phone, Connect says so and sends the owner to the dashboard.
- **What goes with the pairing.** When it ends, by "Remove this device" or a rejected token, the app deletes the chat, the copies of files (§7.6), the cards in memory, every notification and the record of the last crash. What was saved is the owner's own and stays. After a rejected token it also stops reading cards, whichever call learned of it, until the phone is paired again, "Try again" is tapped or the app comes to the front anew.
- **Web links** ("Web companion", "Open in web") open the configured address's companion page while the phone is not paired, as before; once paired, the pairing's `public_base_url` when the server gave one, else the configured address. They are never hidden.

### 7.6 Chat

The owner's private Telegram chat and the app are one conversation (F127). The server keeps it; the app shows it and writes into it. [companion-chat.md](../reference/companion-chat.md) has the calls and their answers, this section has the rules of the app.

**Reading**

- **Only while the chat is on screen** and the app is in front. Leaving ends the read that waits for news, and no other follows.
- The first read brings the newest page. Each further one names what the app has seen, and the server holds it for up to 20 s until something changes. So a reply grows on the screen while Nous writes it. Earlier messages load as the reader nears the top; meanwhile the screen says "Loading earlier".
- **Only the current conversation.** Every page says where it begins (`start`). What lies before that is let go after the sent messages have been matched with it, so New chat gives an empty screen, on every device. The app never decides this by its own clock. With a server that does not send `start`, the messages before a New chat stay above a line "New chat".
- **A page counts as a whole or not at all,** or a message could be missing without a word. A lost read goes out again after 1, 2, 4 … 30 s, and at once when the network changes.
- What the app does not know stays visible: an unknown role as a plain message, an unknown part as "This needs a newer app."
- **Messages are held in memory only.** On disk (`chat.json` in `noBackupFilesDir`) are the draft with the uploaded files that wait with it and what has not been sent, and in the cache the files that were looked at or are being uploaded.
- The list keeps its end in view while a reply grows. For a reader who has scrolled up it stays where it is.
- Lines that begin with `>` are a quote in a reply, but not in a card, and not where one figure or `>=` makes it a limit ("> 100"): indented, in quieter ink, with a thin neutral line at the side. It can hold paragraphs, lists, code and up to three quotes more. A screen reader says "Quote" before it.
- A fence in a reply stands on a panel with "Copy" above it, which copies its exact content. It is a text, in the letters of the reply, when its language is `text`, `txt`, `plain`, `plaintext`, `markdown`, `md` or `email`, or when it has no language and a line of more than 80 characters. Everything else is code, with its language named. Long lines are wrapped in both; what is aligned by tabs, drawn lines or gaps between words (not after `.`, `!`, `?` or `:`) is code that moves sideways (`Block.CodeBlock`). Cards keep their plain code block. The outermost quote of a reply has the same "Copy" and keeps its thin line without a panel: it copies the words without any mark, a link with its address behind it.
- The text of a reply can be selected. Its web and mail links open outside the app.
- **"Copy" in the last line of every ended reply with text** ("Details" stands behind it) takes what the reader reads, in order, with an empty line between the parts: texts without any mark, tables as lines with tabs, a picture or video from the web as its title and address (`ChatMessage.copied()`). Steps, charts, files, quick questions and cards stay out. A reply that was stopped or cut off has it too.
- **"Read aloud" behind "Copy"** reads the reply with the voice that is chosen in the settings of the dashboard, for all devices together: a voice of the device, which is the default, or one of Deepgram. It says "Stop" while it does. `ChatMessage.spoken()` says what is read, by the examples in `tests/fixtures/chat/spoken.json` that the web reads too: prose without marks, a table, chart, card or code block by its name ("Table on screen."), a bare address as "Link", no emoji, no files and no steps. A reply with nothing else than such names has no button. Of the device, only an English voice is used that is installed and works without a network, the one chosen in Android's settings first, then those of the other installed speech engines; without one it says "This device has no English voice installed." `data/Sounds.kt` keeps to one sound at a time. The reading ends with the button, another reply, a sound or video, a call, another conversation, the chat or the app being left, the lock and the end of the pairing, and never goes on by itself. The screen stays on meanwhile. With the voice of the device nothing about it leaves the device.
- **[A voice from Deepgram](../reference/companion-chat.md)** is spoken through Nous: the app sends the number of the reply and never talks to Deepgram itself, but Nous sends the text of the reply there. The app asks which voice is chosen (`GET /conversation/voice`) each time the chat or Settings comes to the front, so a press waits for nothing but the first piece. `Sounds.fromNous()` asks for the first piece (`POST /conversation/voice`) and, while one is heard, for the next three, because a long sentence can take longer to make than a short one before it lasts. They are heard in order, a refusal counts only when its turn comes, and none is asked for a second time, because each costs money. Stop ends all requests. The sound stays in memory; no file is written. What does not come in time (the first piece of a finished reply 15 seconds, any other 45), comes incomplete or cannot be played is read by the voice of the device, from that piece to the end (`GET /conversation/voice/<reply>/pieces`, fetched while the first piece plays) or else from the start, with one short line below the reply that says so. While Nous still writes a reply, "Read aloud" stands below its working line once the message says `voice_ready` and the voice from Nous can be used; it begins by itself only with the switch "Read replies aloud". The player asks for the next pieces until Nous answers 204: a 202 means that it is not written yet and asks for the same piece again. If the voice stops before the reply has ended, the device reads on once it has. A Nous without these addresses means the voice of the device. Settings name the voice in use; it is changed on the web only.
- **The switch "Read replies aloud"** in the chat, off at first and kept on this device, reads the reply to what is sent from this device by itself. `ReadReplies` in `:core` decides which one: only the reply to the last message, next step or answer to a card that was sent while the switch was on, once, in memory only, so nothing speaks by itself after a new start. It begins when Nous has written enough of it for the voice from Deepgram, or at its end with the voice of the device; a reply that failed or was stopped stays silent. A reply that got ready while the chat was left stays silent too: the first complete answer after coming back decides. Sending something ends what is being read, and switching off ends what began by itself. The screen stays on for at most five minutes while the chat waits for such a reply. Nothing begins over music, a call, a sound of the chat or another reading, nor while a screen reader is on (`Sounds.begin()`).
- What Nous is doing stands in words below the reply ("Nous is thinking", "40 sec" since the question). A reply that ended early says "Stopped", "Nous could not finish this reply" or "This reply was cut off". While the chat is off, one still being written says "Nous finishes this reply. You see it when chat is on again." A screen reader hears that work has begun and that the reply is there (one under 300 characters in full), not the text as it grows; also "No connection to Nous", "Connected again" and "New chat started".
- A moving sign stands to the left of those words and shows by a picture what kind of step runs (`ui/WorkSign.kt`; how it looks and when it rests is in `DESIGN.md`).
- **One line while Nous works**, by [Progress in the chat and in Details](../reference/companion-chat.md#progress-in-the-chat-and-in-details). When the server sends the steps of a reply, the name of the running one stands in place of those words, cut off where the line ends, with the whole time and "Details"; between two steps it says "Nous is working". The line is as high for every step. The app counts the time on from the moment the values came in, once a second and only while the reply is on the screen. A step of a minute or more adds "This step is taking long." An ended reply says "7 steps, 4 min 12 sec." A line of its own below, in the error colour, names what did not work: "1 step did not work: Searched the web.", or with several "2 steps did not work." A press on it opens Details with that step, or the first of several, in view. A screen reader hears the name of each new step once, never the time.
- **Up to two next steps under the newest reply** (`NextSteps` in `ui/ChatMessage.kt`, `Chat.offers` and `Chat.takeStep`), by the rule in [companion-chat.md](../reference/companion-chat.md#next-steps): plain text, one press for each reply, nothing in the first half second, never in an earlier conversation. A lost answer leaves the buttons, and a second press sends the same request. After `STEP_GONE` the words stand below the draft in the message field.
- **"Details" opens all steps** (`StepsPanel` in `ui/ChatSteps.kt`): "What Nous is doing", then "What Nous did", with what Nous sees now, each step with its time and a bar for its share, the reason of the running one, and at the end the time for thinking and writing. A failed step says why in Nous's own sentence, such as "It took too long.", or "It did not work." when there is none. It follows new steps only for a reader who is at the end of the list. It stays with its reply until the owner closes it or goes to another screen, the reply is no longer there or the chat has ended. A reply can be without steps for a moment, because the server takes a short "Thinking" away when it ends: then one line says "The next step appears here.", or "Nous took no steps for this reply." when it has ended.
  - Where two columns fit it takes the right one, in place of a card or the cards, which come back when it closes. There it goes on from the newest steps to those of the next reply as soon as that has its first one; on an older reply it stays.
  - Elsewhere, and always in "Earlier", it is a window over the chat: the whole screen below 720 dp, else 420 dp at the right. It stays at its reply. Back closes it first.
  - It closes with New chat, another conversation, Cards or any other screen, and when the chat may no longer be read.
- When Nous answers but cannot check a paired phone, as when cards are switched off, the chat and the list say "Nous can't check this device" and that the connection works, and the app goes on trying.
- The app asks for `tables=1` and draws a table with the layout of the cards' `DataTable`, without its limit of six columns. One wider than the text moves sideways; columns past the widest table the phone can draw are left out, and a line below says how many. While a reply grows, a table that has only begun is held back until its second line is there.
- It asks for `charts=1` too and draws a chart at its place in the reply: lines with their gaps, bars from one line at zero, or up to four figures. Where bars have less than 60 dp each, or their names and numbers no room, they become rows. A finger on a line chart names the nearest value below it. "Show numbers" opens the chart's numbers as a table; when nothing can be drawn, the table is there at once. A screen reader hears the sentence of the shared cases (`tests/fixtures/chat/charts.json`). A chart of a kind this app does not know reads "This needs a newer app."

**Pictures, videos and files from Nous**

- A picture stands in the reply, at most 320 dp high and never larger than it is; its room is there before it comes. A tap opens it on the whole screen, where two fingers or a double tap bring it closer. A video of which the server has a still picture (`preview`, fetched with `?preview=1`) shows it in the same room, with the sign to play and its length, above its row; the still also stands in the player until the video does. Without one, or if it cannot be loaded, the row has the button to play. A video and a document have a row with name, kind and size; a video plays on the whole screen after a press on Play or on the row.
- **One copy of each file** (`data/FileCopies.kt`), in `cacheDir/chat-files` under its id, serves the reply, the whole screen, the player and Save. It is fetched when its picture comes into view or after a press, once for everybody who asks, and no longer than somebody waits for it. The app counts the bytes, takes at most 50 MB, and compares the length before the copy gets its name; so half a file is never shown. The folder keeps 200 MB, and what was not used for the longest time goes first, never a copy in use. Android may empty it at any time; then a file is fetched again.
- **They go with the messages:** when the pairing ends or this device may no longer chat, the app ends the downloads, closes the whole screen and deletes the folder.
- **The player is Android's own** (`data/VideoPlayer.kt`) and reads only finished copies, so a video starts when it is all there. In the background it is given back, and it comes back paused at the same place. What it cannot decode says "This device cannot play this video.", with "Open with" and "Save to device" below it.
- **An audio file plays in its row** (`data/Sounds.kt`, with the same player): Play or Pause, the name, how far it has got, a line to jump in once it is open, and Save. It is one by the type the server gives it, or, for a file from before the server knew sounds, by its ending. It is loaded whole into the app's cache and saved nowhere else.
  - One plays at a time: another sound, a video or a call pauses it, and only the person starts it again, where it was. It goes on over scrolling, cards and the other screens. It ends when the app leaves the screen, with a new chat and with the pairing. The screen stays on while it plays.
  - What cannot be decoded says "This audio cannot be played here.", one that did not come "This audio could not be loaded." with Play for another try, one that is gone "No longer kept".
- **Memory:** a picture is read at the size it is shown, from what the file itself says about its size; on the whole screen at most twice the pixels of the screen. A moving one rests out of view, in the background and when the device shows no animations. On Android 8 it shows its first picture.
- **Save** opens Android's own page (`ACTION_CREATE_DOCUMENT`) with the name filled in, starting in Downloads; it needs no permission. To leave it changes nothing. The file is fetched first and written then, so that one that does not come replaces none. What was written in part, or stayed empty, is deleted; when the app is ended meanwhile, at its next start, which then says "The app was closed in between. Press Save once more." A whole file, or one that was there before and was not touched, stays (`Unfinished` in `data/Downloads.kt`).
  - **The message** (`SaveMessage.kt`) tells what became of it: "Saving <name>" with how much has come, if it takes more than half a second, then "Saved: <name>", or "Not saved: <name>" with the reason and, where it can help, "Try again". It stands at the lower edge on every screen, above the message field, the bar or the controls of a video, for six seconds or as long as Android's setting for such messages asks. It does not lie over a player of YouTube or Vimeo; there it waits until that is closed.
  - **The row** has the same height before, during and after it, because a chat that follows its end moves with every line.
- **"Open with"** stands beside "Save" for every file, whatever its kind, also under a picture: nothing has to be opened first. In large text and on a narrow screen both stand below the name. It shows Android's list each time, also when a single app can open the file (`EXTRA_AUTO_LAUNCH_SINGLE_CHOICE`), so that no app is ever taken silently. The other app gets the right to read that one copy, under its real name (`data/SharedFiles.kt`, a provider that is not exported and only reads). Without an app for it the message says "No app on this device can open it." and offers "Save"; to know that, the manifest asks to see the apps that open files (`<queries>`). A text goes to an app for plain text when there is none for its own kind. "Share" is offered where a file is open; the app itself is left out of that list.
- **A tap on a file opens it in the app** (`ui/FileReader.kt`). `FileView` in `:core` decides how: by the type the server gives, and by the ending of the name where the server says only "binary" or "plain text".
  - It is read in the pane beside the chat where two panes fit, with "Hide", and over the whole screen elsewhere, with "Close". What it covers stays as it was. It closes when its screen is left and with the pairing. Around it stand its name, "Open with", "Save to device" and "Share", as for a picture or a video.
  - **Markdown** has the look of a reply. **Text, code, XML and YAML** are wrapped and can be selected, and "Copy" takes all of it up to 200,000 characters. **JSON** gets a line for each value; one with comments stays as it is. **CSV and TSV** are a table whose names of the columns stay in view; what stands between the cells is found in the first line. **PDF** pages are drawn by Android's own reader; two fingers or a double tap make them larger.
  - Of a file above 500 KB (Markdown 200 KB) the beginning is shown, and a line says so. Only what is in view is laid out. What is not UTF-8 is read as Windows writes it; no content can make the reading fail (`FileText`).
  - Any other kind, such as a Word document or a ZIP, goes straight to Android's list.
- **A web page out of a file is foreign**, because it can come from a mail or the web (`ui/WebPage.kt`).
  - It has a web view of its own without cookies, storage, files or a bridge into the app. It stands at an address that exists nowhere (`file.invalid`), and the header `Content-Security-Policy: sandbox` gives it an origin that is nobody's. It has no web sockets and no frames.
  - Nothing reaches the internet before a press. The app refuses what the page asks for, and the rules of the page close sound and video as well, because an older web view can fetch those without asking. Every web view opens some connections without asking: early ones (`<link rel=preconnect>`) and those of WebRTC, and it has no switch for either (measured on web view 149). So until the press the page is a `StillPage` (`:core`): its scripts are off, and links to styles, early connections and frames are taken out. A chart that a script draws needs the press too.
  - A line above the page says why and names the addresses it asks for, with "Allow", or with "Load them" when it has no scripts. The press holds for this file until the app starts anew.
  - After it the scripts run and the app fetches the parts itself, with the client that never has the device token: over https only, never from Nous's own address, also not when another address leads there. A web view would tell each address the app's id. Only an early connection and WebRTC still pass the app by; neither carries the app's id or the token.
  - A link opens in the browser after a press. Nothing else leads the page away.
- When Nous no longer has a file, "No longer kept" stands in its place. After a lost connection or without room on the device, the app says so and offers "Try again".

**Pictures and files from the owner** (`data/Uploads.kt`)

- "Attach" beside the message field opens Android's own pages for pictures or for files; neither needs a permission. Up to five go with one message. Each has a row above the field with its name, how far it has got and Remove; a failed one says why, in the server's words, with "Try again". A video is refused before it is copied, as Nous takes none from the owner.
- **A file is copied first** (`cacheDir/chat-uploads`), then uploaded, since the other app's permission to read it can end at any time. When Nous has it, the copy becomes the one that the chat shows.
- **Pictures that Nous does not read,** such as HEIC from a camera, and those above 20 MB become a JPEG on the device, the right way up (Android 9 and later). What cannot be read goes out as it is, and the server says what is wrong with it.
- Send waits until all of them are there. What Nous has already is kept with the draft when Android ends the app; an upload that was still running is not. A refused message keeps its words and its files, and a tap brings back both. "/new" starts a new chat, and the files wait for the message after it.
- **"Share" in another app** puts pictures, PDFs, text files and words into the message field (`Share.kt`); no message goes out before a press on Send. Only an address another app offers is taken, never a path and never one of this app's own, and the name it gives is used only as words. Without a pairing or a chat, one sentence says so and nothing is taken. A share without any usable address says "Nothing was attached."
- When the pairing ends, uploads stop and their copies go.

**Sending**

- **First stored, then sent.** A tap on Send stores the message with an id of its own and empties the field, both in one write. Only then does the request go out. Every try carries the same id (`client_id`), so the server counts them as one message.
- **One at a time, in the order of the taps.** The next one goes when the server has accepted or refused the one before, not when its reply is there. Otherwise two messages could change places, or one could land on the wrong side of a New chat. A question whose turn has not come says "Waits its turn"; the line of a New chat says "Nous is still finishing its last answer." while an older reply goes on.
- **By itself only for a minute after its tap.** Without an answer, or after an error of the server, the app tries again after 1, 2, 4 … s; while Nous is busy (429), every 5 s. Then the message reads "Not sent. Tap to try again". An old "yes, do it" must not go into a conversation that has moved on. For the same reason a new start of the app sends nothing by itself.
- **Then only by a tap on that very message:** after its minute, after a new start of the app, and when the chat was off, missing or not for this device. Neither Send nor "Try again" nor "Check again" takes it along. What waited behind it stays with it, each for its own tap.
- **A refusal of the message itself is final,** for example when it is too long. The server's sentence stands below it, and a tap puts the text back into the empty field.
- Under a question whose reply failed or was cut off without a word stands "Send again". It sends the same text as a new message. A next step and a message that a page wrote do not have it.

**New chat and Stop**

- **New chat** (the button, or a typed `/new`) starts a new conversation, for Telegram too. It waits in the same queue as a message and is repeated like one, with an id of its own. One that never reached Nous, or that Nous refused, is dropped, and a notice says so: later it would cut the conversation in the wrong place. What was written after it waits for a tap of its own, because it was meant for the new conversation. The old messages go to Earlier. While a reply there is still being written, a line above the message field says so, with "Show", which opens that conversation, and "Stop", unless it was asked for in Telegram. The draft stays, so the app does not ask first. Directly after another one, or in an empty chat, the button is paused and a typed `/new` does nothing.
- **One button beside the field:** Send with text in it, also while Nous writes; Stop with an empty field, while a reply is being written that was not asked for in Telegram.
- **Stop means the reply that is being written at the moment of the tap,** never one that waits its turn. Without an answer it goes to the same reply again while the chat is on screen. The button pauses until the list shows the end, so a second tap does not stop the next reply. For half a second after Send a tap on Stop does nothing, so a double tap on Send does not stop the reply.

**An alert when Nous has answered** (`ReplyAlerts.kt`)

- For a question asked in this app, on the device that asked: the server sends it there alone. While the app is in front it says nothing.
- The push carries the id of the reply and `done` or `failed`. The app asks our own server for that one reply: "Nous answered" with the first line of the answer, "Nous sent a file" or "Nous sent a chart" for one without words, "Nous could not finish the answer" for a failed one. Without a reply within eight seconds it says "Nous answered" alone. A reply that was stopped, or after which a new chat has begun, brings nothing.
- There is one, and a newer answer takes its place. It goes when the chat is opened, with the pairing and with the right to chat. The newest answer that was shown, or that came while the app was in front, is remembered for an hour, as long as a push lives: a later try of its push, or of an older one, brings nothing. The locked screen follows the rule of Updates: the title alone where the owner hides private content.
- A tap opens the chat where that answer begins. When another conversation has begun since, on any device, it opens the earlier one at that answer.
- It has a category of its own in Android's settings, "Answers in the chat". When a reply brings a card that asks for a decision, only the card's alert comes: with the category of the cards switched off, such a reply makes no sound.

**Earlier**

By the contract of [Earlier conversations](../reference/companion-chat.md#earlier-conversations). `Earlier.kt` in the core holds the list and the open conversation in memory only, apart from the chat: what the chat shows, where it reads on and what waits to be sent stay as they are.

- **The list** has the days as headings, the newest first, and stands for the days of the device's time zone. "Today", "Yesterday", "Last 7 days" and "Choose dates" narrow it. In the calendar only days with a conversation can be pressed: one day, or the first and the last.
- **A conversation opens at its first message** and loads on, 100 messages at a time, when the owner scrolls near the end of what is there; "Show more messages" at the end does the same. When a page is lost, the end says so and has "Try again". Nothing that is being read moves. It is read anew each time it comes back on the screen, as far as it was open, because a card in it can have ended.
- **For reading only:** no field and no Stop. A quick question without an answer says "Not answered". A card shows its title with "Open in Cards", where it is answered.
- **Back** leads from a card to the conversation, from there on a phone to the list, and then to the chat with its draft. The places in the list and in the conversation stay.
- **Search messages** at the top of the list looks for literal words in the messages Nous keeps, by the contract of [Search messages](../reference/companion-chat.md#search-messages). What is found takes the place of the days and the list, 20 messages at a time, with at most four requests for one press; "Show older" goes on. The line below the field names the words the results belong to: "20 messages found so far for "peas"." while there are older messages to search.
- **A message that was found** opens in its conversation, which is read from its beginning until the message is there. Meanwhile the screen says "Loading messages.", and Back ends that. When the message is gone, the screen says so.
- **The words and what was found** are held in memory only, by `Earlier.Search`. What was found stays while other words are typed, when the tablet is turned, while a message, a card or Settings is open, and without a connection. It goes with the next search, with "Clear" or an emptied field, when "Earlier" is left, and when the chat is off, asks for a sign-in or may no longer be read here.
- **It goes with the messages:** when the pairing ends or this device may no longer chat.

**What Nous sees**

The page in its browser or the screen of a computer it uses, by the contract of [Pictures of what Nous sees](../reference/companion-chat.md#pictures-of-what-nous-sees) (`views=1`). For watching only, while it is in use and for 3 seconds after.

- **Under the line of the reply** at most 280 dp wide, "What Nous sees now" below it. With two columns it takes the right one instead, with its name, the step's reason, Hide and Details, unless an update, a card, the list of updates or Settings stands there. Cards in the rail brings the cards back and sends it into the chat; Hide lasts for the reply. While the steps of that reply are open it stands with them, also after Hide, and nowhere else.
- **While the owner is at the cards** it waits in the chat: as long as a field beside the chat has the focus, and for 30 seconds after the last touch or scroll there.
- **With "Chat and cards side by side" off** the chat, where it stands alone in a window wide enough for two, lends it the right column for that time, as wide as chosen before, and then takes the whole width again. The reader stays at the same words. While the owner writes (the message field has the focus and text in it, or a quick question is being filled in) the column neither comes nor goes.
- **One picture loads at a time**, only the newest, and only while its place is on the screen and the app in front. The one before stays until it is there.
- **A tap opens it large**, with Previous and Next, and it follows the newest. Afterwards each step in Details offers "Show 8 pictures", of one run the newest 200.
- The copies lie in the app's cache with the attachments, go with the pairing, and after 7 days when the app next comes to the front.

**Updates**

What work in the background has brought, by the contract of [Updates](../reference/companion-chat.md#updates). `Updates.kt` in the core holds the list and the open report in memory only: the list can be read without a connection while the app runs, and no report is written to disk.

- **A place of its own** between Chat and Cards, with the count of what is unread. It is there only when the server has Updates and this device may chat. In a window with room for two columns the list takes the chat's place and the chosen update stands beside it, also with "Chat and cards side by side" off; one opened from the chat stands beside the chat.
- **The list** begins with "Needs a look": what the server marks so (`needs_look`; without that word of the server, a warning) and is unread or from today. The rest follows by days. One that was opened stays under "Needs a look" until the list is left. All, Checks, Tasks and Goals ask the server for one `group`; they are there once it names a group, and the choice lasts while the app runs. An unread row is bold and says "Unread", a warning says "Warning". "Mark all as read" goes up to the newest row shown, so that one which came since stays unread. It is there only under All, because it marks those of every group. Whether one is read is the server's to say, for every device.
- **A report** opens in full, drawn by the parts of a reply: text, tables, charts, files, text with "Copy". While it is on the screen a new mark reads it again, so that a file which comes later appears. Opening it marks it as read. "Ask about this" leads into the chat, with "About: <title>" above the message field until it is sent or removed; the message sent carries the same line, which opens the report.
- **A finished task** of the owner is one line in the chat that opens its result.
- **No timer of its own:** every read of the chat brings the count and a mark that changes with the updates. A new mark reads the list again while it is on the screen or while a notification of an update stands.
- **Notifications** (`UpdateAlerts.kt`). The push carries the id and the kind only. The app asks our own server for the title and the first lines, and without an answer within eight seconds says "Nous has an update". Nothing is shown for one that was read already, that is gone or that this device may not see, nor while the app is in front with its chat live. Reports are silent, warnings and results have a sound; several stand as one group. For the locked screen each has the neutral line, which Android shows where the owner lets it hide private content. One that was read on any device goes at the next contact with the server, or, while the list shows another group, once all are listed again or none is unread. Settings has a button to Android's page for all of this.

**Quick questions**

A small question in a reply, by the contract of [Quick questions](../reference/companion-chat.md#quick-questions) (`cards=1`): a title, up to four fields and one to four buttons. `QuickCard.kt` in the core reads it, `Chat.kt` holds its form and sends its answer.

- **An answer is a message and never an approval.** It goes to the chat's own message call only. The question stands nowhere but in its reply, raises no notification and does not count as "Needs you". So it also looks different from an approval: "Quick question" above its title, one thin line around it, no filled button.
- **All its words are plain text,** without Markdown or links. A card with a kind of field this app does not know reads "This needs a newer app."
- **One try for each press.** Meanwhile every button of a quick question waits. When Nous is busy or does not answer, the form keeps its values and says so below the buttons, and the next press sends it again. Without a needed value nothing goes out, and the field says what is missing. The draft in the message field stays as it is.
- **A press just after the card moved or changed does not count,** as with the approvals.
- **Afterwards** the title stays, with "Answered: Tuesday" or "No longer open" below it. The app takes this from the card, from the answer to its press, from the owner's own message (it can come from another device) or, at the end of the card's time, from its clock. A read that was made earlier does not open it again.
- **What was typed or chosen** is held in memory while the app runs, also when the row or the screen is left, and goes with the messages.

**Pictures and videos from the web**

By the contract of [Pictures and videos from the web](../reference/companion-chat.md#pictures-and-videos-from-the-web) (`media=1`).

- **No other site is asked for anything before a press.** The button names the host that the app then contacts: "Show picture from images.example.org". The press counts for this one item until the app starts anew.
- **What shows before the press comes from Nous,** by `GET /companion/previews/{key}` with the device token, like a file of the chat. The key is a checked one: of a picture as the server gave it, of a video its site and id, never an address.
  - A video of YouTube or Vimeo, in a reply or on a card, is a button in 16:9 with its picture, the sign to play and the name of the site. It is asked for when the button comes into view.
  - A picture that Nous keeps stands in the reply at its own shape. A tap opens this same copy large, and "Open images.example.org" below it leaves the app.
  - Without a picture the button with words stands there. The app asks Nous for that one again once it has connected anew.
- **The request to the other host carries nothing of this device:** neither its token nor a cookie. A redirect is not followed. What cannot be shown offers "Open <host>", which leaves the app.
- A picture then stands in the reply, and a tap opens it large. MP4 and WebM play in the app's own player on the whole screen. YouTube and Vimeo play in their own player on the whole screen, by the rules below.

**Videos of YouTube and Vimeo** (`ui/WebVideo.kt`). The button names the site ("Play video from YouTube"), and `data/CardMedia.kt` builds its address from the id of the video alone.

- **A web view for one visit.** It is made on the press and destroyed on Close, on Back, and when the pairing or the messages go. A tapped notification or a share closes it too. In the background it stands still, its sound too. When the app is in front again, YouTube's player goes on by itself. After more than a minute away the player is closed instead, and the chat stands where it was.
- **Closed off.** Cookies, page storage, files, location and other windows are off, every permission is refused, and nothing of the app can be reached from the page. The cache is cleared on closing, and what the page kept in another way when the app starts anew. No token and no address of Nous goes along.
- **Only the player is a page there.** Another address opens outside the app, after a tap. Vimeo may load its own player again, after its check for robots.
- **What the sites learn:** the id of the app, which YouTube asks for as the referrer and which Android adds to every request of a web view (`X-Requested-With`), also to the hosts from which the players load; and what a browser sends. The name of the browser leaves out the model of the device, and differs from the web view's own name so that a page which asks for the model gets an empty answer (measured on web view 149).
- **"Open on YouTube" or "Open on Vimeo"** stays below the player, for a video that may not be played elsewhere. A video that needs a protected-content id of the device does not play here.

**Cards inside replies**

A card stands in the reply that brought it. It is the same live card as under "Cards", from the same stream (§7.3). The first line that fits counts:

1. **Answered on this device:** the answer, and when Nous took it, as long as the app runs. The phone holds it in memory only; after a new start line 2 fits. When Nous asks a new question under the same id, that one is shown live. In the list of cards and on an open card it goes when the person leaves the screen.
2. **Closed:** the server's sentence, without buttons. Only the server says that a card is closed, and one that was read as closed does not open again.
3. **In a newer message too:** "Shown again further down"; a tap goes there. So a card has its buttons in one place only.
4. **Open:** a card whole, with its buttons. A micro-app short: its title, the time of its last update, its first two parts, "Open" for the rest, and "Close for good", which asks first.
5. **Not there:** "Loading". The app reads the message again, then asks for this one card, and at last says "This card couldn't load". Nothing says "Loading" for good. Without a connection it says "Offline", and on a phone that Nous refuses "Open cards are not shown on this device".

**Without a connection, without a chat**

- **No connection:** the messages stay and typing goes on; the button is off. A notice at the end of the list says so and has "Try again".
- **The chat is switched off, or the server has none:** the messages stay, and a notice with "Check again" takes the place of the field. When the server has none, it reads "Nous has no chat right now. What you have not sent stays on this device." Only the first read after a start or a new pairing can find that. Once the app has read messages, the same answer counts as no connection.
- **The server decides whether this device may chat.** If not, the notice says so, in the server's words if there are any, and shows the way to the cards. The messages go from the screen and from memory; the draft and what has not been sent stay. The pairing stays too, and the cards go on working.
- **Pair this device, or sign in again:** the notice says which.
- While such a notice stands in place of the field, the app does not read the chat. It starts again when the chat is opened anew, "Check again" is tapped or the network changes.
- **The app opens on the chat,** and Back leads there from the cards; without a chat, Back leads to the cards. From Settings, Back leads to what was open before, a card at the place it was scrolled to; when that card has ended, the chat has closed or the app was started anew meanwhile, Back leads as from the cards. When the first answer says that the chat is off or that the server has none, the app goes to the cards once, unless a message or a draft is held or the person has gone somewhere else. A phone that is not paired, or may not chat, stays on the chat, where the notice says what helps. "Chat" is always in the bar at the bottom, so nothing appears by itself later.
- **Removing the phone,** or a token that Nous rejects (§7.5), ends every request of the chat and deletes messages, draft and unsent messages. "Remove this device" does this first, so nothing goes out while Nous is asked.

**On a tablet**

- From 960 dp of window width and 480 dp of height the chat keeps a column of its own at the left. Beside it stands the open card, else Settings, else the list of cards. From 600 dp there is a rail at the side and one column. The measures are in `DESIGN.md`, "Columns"; `layoutFor` in `AppShell.kt` decides.
- The two columns are the owner's choice: "Chat and cards side by side" in Settings, which stands there only where there is a chat and the window has room for both. Off, it is one column with the rail. The change shows at once; the open card, the typed text and the reading place stay.
- The line between them is dragged at a handle. The column widths follow the finger, and each stays at least 360 dp wide. The width is kept when the finger lets go, as a share of the room beside the rail: another window fits it to its own size and does not change it. A double tap brings the usual widths back. Arrow keys move the handle by 5 of 100, and a screen reader has "Wider", "Narrower" and "Usual width". Both choices are in `companion.properties`; "Remove this device" forgets them.
- A tap on a card or an app, in the chat or in the list, opens it beside the chat. "Hide" and Back close it and the list returns; Back once more leaves the app. Held upright, the card covers the chat.
- When the tablet is turned, the chat, the open card and Settings keep what was typed, their scroll position and the keyboard, as long as they stay on the screen. The chat keeps draft and place also behind a card. The list of cards starts at its top again.
- While the chat is off or not allowed for this device there is one column, so that the cards have the whole window. The app asks for the chat again on each return and once a minute; once it answers, its column appears, and what is open beside it stays as it is.

**Left out on purpose:** search, taking a picture, voice, and deleting messages. A micro-app appears when it is finished, not part by part.

### 7.7 Several people

One device can be connected for several people. Each has a Nous of their own, normally at an address of its own; a person is told apart by their pairing, so two can also have the same address.

- **What each has.** `People` holds one `AppGraph` per person: address, name, pairing, connection, chat, cards, updates, settings and notifications. `Home` says where their things are. The first person keeps the places of an app that knew one person (`noBackupFilesDir`, `cacheDir`, the Keystore key `nous_device_token_v1`, notification tags without a prefix), so an update moves nothing and asks for nothing. Every further one has `people/<id>` in both folders, a key `nous_device_token_v1_<id>`, preferences and notification tags with the id, and an `installation_id` of their own. The id is made on the device and never used again. Only the appearance and who was on the screen last belong to the device.
- **Adding.** "Add a person" in Settings, and in the list at the top of the chat, leads through Connect and Pair. A link does it in one step: `nouscompanion://connect?a=<address>&c=<code>&n=<name>`. The app shows "Connect as <name>?" with the whole host name and asks nothing of that address before "Connect" is pressed. Only an https address is taken, and none with a name or a password before the host. A link never takes the place of a pairing: beside one it adds a person. When somebody here has the same address already, the screen says so. A place that did not get as far as a pairing is deleted, at the latest at the next start.
- **Sharing** from another app begins to upload before Send, so with several people the app asks "Who is this for?" first. It then waits for that person's screen lock where it is on.
- **Names.** `POST /a2ui/devices/redeem` can answer with `person`; else the name of the link counts, else "Person 2" by their place. The person can change it in Settings, for this device only.
- **Changing.** With two or more people their initials stand in a round button before the title of the chat and open the list; Settings has the same list. With one person there is neither. Only the person on the screen is connected. A change ends the stream, Read aloud and other sound, the full screen and "Open with" of the one before. An upload stops and begins anew when they come back; what they typed stays with them. A file that is being saved is saved.
- **Ask for the screen lock** is a switch for each person, off at first. It uses Android's own question for fingerprint, face, PIN, pattern or password (`createConfirmDeviceCredentialIntent`), also to switch it on or off, so a device without a screen lock cannot have it on. The app asks when it starts, on a change to that person, and after a minute away. Until then nothing of theirs is drawn, and the list of recent apps shows no picture (`setRecentsScreenshotEnabled`; before Android 13 `FLAG_SECURE`, which also ends screenshots). Their notifications have neither a name nor anything of the content; switching it on also takes both off those that are there. It protects what the app shows; the files on the device are protected as in §7.4 and §7.5.
- **Notifications** come for everybody who is connected. Each message carries `installation`, the `installation_id` it is meant for; one for an id that is not here is dropped, and one without the field counts only while one person is connected. With several people the notification has the name. A tap changes to that person, behind the screen lock where it is on. That the app is in front makes a notification unnecessary only for the person on the screen.
- **One Firebase project.** Google's service knows one project per app and process. The first person whose options are valid starts it, the one on the screen before the others. The servers of all people on a device therefore need the same project. For somebody whose Nous names another one no token is registered, and Cards and Settings say why. Each of these servers holds the one push token of the device, so sharing a device is meant for people who trust each other: a server that learned the `installation_id` of another person could show a card notification in that person's name. The words of update and reply notifications come from the person's own server and cannot be forged this way. The app therefore never writes an `installation_id` into a log, and shows only its first eight characters.
- **Removing** a person (§7.5) deletes their folder, cache, key, preferences, notifications and the record of a crash that happened while they were on the screen, and leaves the others as they are. When Nous did not confirm the revoke, a message says so over the next person's screen.

### 7.8 Pages

A page that Nous made (F130) stands in the list and in the chat as a card with title, summary, what it reads ("Reads: Your tasks, schedules and alerts; Your memory"), whether it can ask Nous, "Open" and "Close for good". "Open" shows it on a screen of its own (`PageScreen.kt`) with "Refresh" and "Close"; Back closes it too. The rules of the web's `page.ts` hold: one page at a time, new data at most every 250 ms, ten seconds to open, and "This page stopped responding" with "Reload" after three missing answers. "Opening page…" covers the page until it has said that it is ready, has taken its colours and data (its answer to the first question after them) and the web view can draw them. A link asks "Open this link?" with its address and opens the browser, and for three seconds after the answer the page cannot ask again; the page only knows the link's name, the address comes from the card. Refresh is `app.refresh` for live data, else the page is loaded again.

- **New data by itself** (`PageUpdates`). A card with `refreshSeconds` is asked for new data in that time, counted from the last answer: `app.refresh` with `auto`, only while the page is ready, in sight and the app is connected. When the page opens, the age of its data counts. The line under the title shows the later of the data's own time and the last check. A failure says "Could not update. Data from 08:10" and leaves the page as it is; after three in a row it stops until Refresh, a new connection or the next opening. Refresh works also while an update runs: that one no longer counts here, Nous ends it and then reads anew, and no other begins before the answer.
- **Questions of the page** (`PageTalk`). A page may ask for the queries that its card names in `queries`, and it hears so in `init` (`can`). The app checks the number, the name and the size of the inputs, asks Nous with `app.query`, one at a time with three waiting and at most 30 a minute, and gives the page the data or one of four codes: `busy`, `refused`, `failed`, `unavailable`. The page never gets a message of the server. What comes back after the page was closed or replaced is dropped.
- **A message of the page to Nous** (`PageTalk`, `PageAsk`), by the contract of [Questions from pages](../reference/companion-chat.md#questions-from-pages). Only a card with `asks` may, and only while this device has the chat. The card says so: "Can ask Nous. You see each message before it is sent."
  - *When.* The page asks after a press in it. The app's own document in the web view looks at that itself (`navigator.userActivation`); what the page says about it counts for nothing. The text has 1 to 500 characters in at most 10 lines, does not begin with "/", and has no signs that cannot be seen. One message at a time, none while a link is asked about or a new chat begins, and none for ten seconds after a Cancel.
  - *The question.* "Send this to Nous?" is a dialog of the app over the page and shows the whole text as it will be sent. "Cancel" and "Send" stay in view, only the text scrolls, and "More below" stands there until its end was seen. "Send" counts 0.7 seconds after the question is there and in front, and anew after another window was over it. Back is Cancel. A new version, Refresh of a fixed page, Close or the end of the page takes the question away unsent.
  - *Sending.* Exactly the shown text goes out, with one `client_id` for every try: without an answer or after a 5xx again after 1, 2, 4 … s for up to a minute, also when the page was closed meanwhile.
  - *The answer.* The app waits up to ten minutes for the reply to this one message, rests while it is not on the screen, and gives the page its text, or one of five codes: the four above and `cancelled`. The line under the title says "Nous is answering", then "Your message was not sent." when Nous took none, or "Nous did not answer. Look in the chat."
  - *In the chat* the message stands like any other, with the line "From the page “<title>”" above it, which opens the page while it is there. It has no "Send again", because the owner did not write it, and its reply is not read aloud by itself.
- **What the web view gets** (`PageWeb.kt`). A small document of the app, which holds the shell of the server, which holds the page: `/a2ui/pages/<id>/<version>/shell` and `/a2ui/pages/<id>/<version>`. The app reads both with its own client, from the Nous of the person whose card it is, and hands them over with all their headers. Anything else gets an empty answer. A document that comes without its rules (`Content-Security-Policy`, for the page also its sandbox and `Connection-Allowlist: ()`) is not shown. The device token is only in the request of the app, never in the web view, an address or a page.
- **What it may do.** No files, content addresses, permissions, windows, cookies or storage, and no JavaScript bridge. The app gives its own document one end of a message channel, once, addressed to its exact origin. That document passes on known words of the page's own window only; the page never gets the channel. `PageTalk` checks fields, lengths and numbers again.
- **Which web view.** Some requests of a page never come by the app, only the headers stop them, and an older web view does not know all of these. So a page opens only with web view 156 or newer, and only after the app has checked that web view itself: it opens ports on 127.0.0.1 and loads two tiny pages in the way it loads every page. One has the rules, the other has none. Each tries a request, a call connection and a change of address, each to a port of its own. The one without must arrive in all three ways, the one with them in none. The result is kept for this package and version of the web view and this version of the app. No result counts as no and is asked for again. Where the check fails, the card and the screen show the summary and "Open this in Chrome".
- **When it ends.** Close, Back, the screen lock, a change of the person or the end of the pairing destroy the web view and what it kept. When the page no longer answers, its process ends as well, because the next page would share it. While the app is not on the screen, the page is told so and its silence does not count.
- **Tests.** `PageCheckTest` (`androidTest`) needs a device or an emulator and is not part of CI: run it with a web view before 156 and with one from 156 on. `tests/test_android_pages_contract.py` compares the rules of the check with those of the server.

## 8. Rendering parity

### 8.1 Coverage target

Everything the web renders:
- **basic, 17:** Text, Image, Video, Icon, Row, Column, List, Card, Tabs, Modal, Divider, Button, TextField, CheckBox, ChoicePicker, Slider, DateTimeInput;
- **nous-core, 21:** ApprovalPanel, ActionReviewCard, StatTile, KeyValueTable, DecisionCard, ConfidenceMeter, MemoryGraph, DagGraph, AppHeader, AppFooter, Section, StatRow, Timeline, Sparkline, LineChart, BarChart, MetricCard, ScoreCard, DeltaList, DataTable, ChipRow.

AudioPlayer is unimplemented on both.

**The usual-range strip and goals side by side (F128)** follow [F096](F096-report-vocabulary.md#34-datatable--a-real-table). `RangeStrip` in `:core` is tested against the web's cases, `tests/fixtures/a2ui/range-strip.json`. `tableWidths` chooses the strip's place, beside or under the text, once for the whole table; `BesideOrBelow` in `ui/catalog/Basic.kt` gives goals all columns or one.

**Pictures and videos in cards.** `data/CardMedia.kt` decides what an address may become, by the rules of the web's `video.ts` and `remote.ts`: a file below `/dashboard/v2/` of the paired server, or an https file elsewhere. Another address is asked only after a press that names its host, for each card and host, and again after a new start of the app. No address of a card ever gets the device token, Nous's own included, and no redirect is followed: then "Cannot be shown here." stands there with a link that opens outside. A YouTube or Vimeo video looks and plays like one in a reply. An SVG shows its description. A copy of such a file counts for an hour, because its address can get a new content.

### 8.2 Fallback

An unported component renders a bordered card, "*⟨Name⟩* isn't supported in the Android beta yet", with **Open in web** (`<base>/companion/a/<surface_id>`). It is never blank and never throws.

### 8.3 Coverage manifest (prop-level ratchet)

`android/catalog-coverage.json` declares:
- every catalog component: `ported` or `unsupported`;
- every prop: `handled`, or `ignored` with a reason;
- the handled values of every enum prop;
- every basic-catalog function, with its known dialect deviations.

Two checks enforce it:
1. **A pytest in the always-on `ci.yml`** walks both `catalog.json` files (`properties` / `allOf` / `anyOf` / `oneOf`) and fails on any component, prop, enum value or function the manifest does not cover. A catalog change therefore turns required CI red until the native side acknowledges it; adding `"ignored": "not yet ported"` is the one-line minimum.
2. **A JUnit test** asserts that the app has a renderer for exactly the components the manifest marks `ported`. It does not compare props.

A name-only check would have missed F096, which added props to components that were already registered.

### 8.4 Themes

**The app has one look and ignores the theme a surface names** (2026-12). By day it has the colours of the web's paper default. When the device is set to dark, it has a dark set of its own. In Settings, "Appearance" offers "Same as device", "Light" and "Dark"; the choice outlives the pairing. From Android 12 on, Android draws the start screen by it too; before that the start screen follows the device. `Theme.kt` holds both, and [DESIGN.md](../../DESIGN.md), section "Android app", describes them. `:core` still reads `com_nous_theme`, but nothing is drawn with it: a surface with a named theme has that theme on the web, and the look of every other card in the app.

Before that, the app had hand-copied token sets of six web themes and applied them per surface. Its `nous-default` stayed dark violet when the web's became paper.

### 8.5 Charts and graphs

- `chart.ts` and `figure.ts` are DOM-free and are ported into `:core`, which has its own tests for them.
- The MemoryGraph and DagGraph layouts are **extracted** from their Svelte views into `:core` geometry. They too have their own tests there; nothing compares them with the web by itself.
- F094/F096 rules carry over:
  - bars zero-based;
  - gaps break lines;
  - lone points drawn as dots;
  - rolling mean computed per finite run;
  - no area fill;
  - tone applied to the judgement, never the value.

## 9. Web companion changes

No production behaviour change.

## 10. Testing

1. **Golden vectors.** Planned, not built: a file of inputs and expected values that both the web's tests and `:core` read.
2. **Parity lock.** Planned, not built. A change of the web companion's sources starts the Android workflow (§11), but turns none of its tests red by itself: whoever changes a rule there checks `:core` too.
3. **Fixture sweep.**
   - Inputs: the 43 examples and the F096 app.
   - Each must parse and walk with **no placeholder or fallback node** for any component the manifest marks `ported`.
   - Expected text is derived mechanically from each fixture's literal strings, not written by the renderer's author.
4. **`:app` (Robolectric, CI).**
   - Renderers against those fixtures, with the same two assertions over the Compose semantics tree.
   - The messaging handler with `ShadowNotificationManager`: post by tag, cancel by tag, channel mapping, tombstone suppression, foreground suppression (priority 0 and 1), reconcile.
   - A test `Application` keeps Firebase and WorkManager out of unit tests.
5. **Server (pytest, Postgres in CI).**
   - config mapping and validation;
   - token upsert, delete, cap, tripwire;
   - properties of the FCM v1 request (every data value a string, priority ∈ {HIGH, NORMAL}, TTL `^\d+s$`, `restricted_package_name`, ≤ 4,096 bytes), not a hand-written mock's say-so;
   - error mapping: `UNREGISTERED`, `SENDER_ID_MISMATCH` and structured token `INVALID_ARGUMENT` clear the token; an unstructured `INVALID_ARGUMENT` does not;
   - intent flag written in the create transaction;
   - the race: block the fake FCM transport on an `asyncio.Event`, resolve, release, and assert a dismiss was sent;
   - dismiss at all three sites and not on replacement; `updated_at` untouched;
   - the migration.
6. **On-device checklist** (user-run, recorded in the PR):
   - real delivery with the screen off (Doze);
   - the permission prompts;
   - cold start from cached options;
   - tap → surface;
   - a web-side resolve dismisses the phone notification;
   - Tailscale down → "offline";
   - on Android 17, whether the `ts.net` address needs the local-network permission;
   - Intl-backed formatting.

## 11. Build, CI, distribution

- **`.github/workflows/android.yml`.**
  - Triggers on `android/**`, `nous/a2ui/catalogs/**`, `tests/fixtures/a2ui/**`, `dashboard-app/src/companion/**` and itself.
  - Uses `actions/setup-java` (Temurin 21) and `gradle/actions/setup-gradle`, with `working-directory: android`.
  - Runs `:core:test :app:testDebugUnitTest :app:lintDebug :app:assembleDebug :app:assembleRelease`.
  - Uploads the debug APK (`nous-companion-debug-apk`), the release APK (`nous-companion-apk`) and the test and lint results, and caches Robolectric's android-all jars.
  - The release APK is the one that gets published: not debuggable, https only, system certificates only.
  - The catalog ratchet lives in `ci.yml` (§8.3), so required CI enforces it; this workflow is path-filtered.
- **Signing and releases.** Every build of `main` that the owner approves becomes a GitHub pre-release, which a phone installs with [Obtainium](https://github.com/ImranR98/Obtainium).
  - Gradle signs both build types with the debug key of the machine it runs on. Such a build does not install over a published one.
  - The beta key is in the GitHub environment `android-release` (branch `main` only, the owner as required reviewer), as the secrets `ANDROID_BETA_KEYSTORE_B64` (a PKCS12 key store, alias `beta`) and `ANDROID_BETA_KEYSTORE_PASSWORD`.
  - After `core` and `app`, the job `release` waits for the owner's approval, and a newer version replaces one that still waits. Approve only the newest run (its page shows the number), and do not start an older run again once a newer one waits or is out: Obtainium goes by the release date, so the older version would then count as the newest.
  - Once approved, `release` checks that the APK is not debuggable and that its `versionName` equals the tag, signs it, compares the certificate with the fingerprint `CERT` in the workflow, and searches the APK for keys, private addresses and home folders.
  - The job `publish` then creates the pre-release: tag `0.1.<run>-beta`, title "Android 0.1.<run>-beta", one APK. The tag stands on the head of `main` at the time of the approval; the built commit is in the release notes. If `publish` fails half-way, run only this job again within a day; that needs no new approval.
  - In Obtainium, turn on "Include prereleases" (off by default), set "Filter release titles by regex" to `^Android ` (the server's releases are in the same list) and leave "Fallback to older releases" on.
  - **To take back a version**, run `gh release delete <tag> --cleanup-tag` and merge the revert. A phone that has the bad version keeps it until the next one is out: Android installs no older version over a newer one, and Obtainium shows no update ("Hide downgrades as updates" is on by default).
  - **If the key is lost**, put the secrets back from the owner's copy. Without a copy: create a new key, change `CERT`, register the new SHA-1 if §6.2 needs it, and on every phone remove the app, install the new version and pair again.
  - **If the key was stolen**, delete both secrets and every release made since, then go on as without a copy.
  - **No keystore is ever committed** (the repo is public) or cached.
  - No `applicationIdSuffix`, because the server selects the Firebase client by package.
- **Versions.** `versionCode = 1000 + run_number`; `versionName = 0.1.<run>-beta`. A local build (versionCode 1) cannot install over a CI build. Do not rename or move `android.yml`: the run number would start again at 1.
- **Repo hygiene.**
  - `.gitattributes` gains `android/gradlew text eol=lf`, `*.bat text eol=crlf`, `*.jar binary`.
  - `gradlew` is committed with `git add --chmod=+x`.
  - `.gitignore` gains `android/local.properties`, `android/.gradle/`, `android/**/build/`, `*.jks`, `*.keystore`.
- **Locally** `:core` builds with a JDK alone and `:app` with an Android SDK; CI is the gate for both.

## 12. Delivery sequence and acceptance

Rule: every notification a milestone can produce for a **template** surface opens onto a fully rendered surface. Micro-apps show fallback cards until PR 5.

| PR | Scope | Acceptance |
|---|---|---|
| 1 — server push | this spec; migration 077; `PushService`; `/a2ui/push/*`; intent flag; three dismiss sites; settings + compose lines | pytest green on CI Postgres, including the race test; ruff clean on new code; inert until configured |
| 2 — `:core` | Gradle project, sync engine, store, pointer, binding and function table, walker, markdown-lite, formatting; coverage manifest + `ci.yml` pytest (everything `unsupported`) | `:core` tests pass locally (JDK 25) and in CI |
| 3 — app shell + push + templates | Connect, Inbox, Surface, Settings; transport; FCM handler + Worker; every component the six builders emit (ApprovalPanel, ActionReviewCard, DecisionCard, ConfidenceMeter, DagGraph, MemoryGraph, KeyValueTable, StatTile, StatRow, Timeline, plus the basic layout, display and Button components they use) | CI builds the APK; the examples that use only these components render with zero fallbacks; notification tests green |
| 4 — inputs | TextField, CheckBox, ChoicePicker, Slider, DateTimeInput, Modal, Tabs, with two-way binding | the 43 examples render with zero fallbacks |
| 5 — parity | AppHeader, AppFooter, Section, charts, report vocabulary, graph-layout extraction, F092.4 activity | manifest `unsupported` = {Video, AudioPlayer} |

The beta is accepted when the user completes the on-device checklist (§10.6).

### 12.1 What actually shipped (2026-09-27, PR #659)

All five PRs landed on one branch, in the order 2→3→4→5→1. The plan assumed
no device or emulator was available; one was set up mid-implementation, and
running the app **changed the outcome** — the three defects below were all
invisible to 116 green JVM tests, a CI `:app` job, the prop-level manifest
ratchet and the 43-fixture render sweep, because each is a property of a
runtime none of those load.

| Found on device | Why the suites could not see it |
|---|---|
| `Pattern.UNICODE_CHARACTER_CLASS` crashes the process on Android (ICU rejects the flag) — every ScoreCard | the JVM accepts the flag, so the pure-JVM `:core` is the wrong place to look. The parity premise was also wrong at both ends: JS `\d`/`\w` are ASCII with or without `u`, `\s` is Unicode either way, and the two engines' defaults differ in opposite directions. `JsRegex` spells the classes out; a source-scan test ratchets it |
| Response bodies read on the main thread — hydration never completed | `/health` is small enough to be already buffered, so the Connect probe passed and only the 44 KB snapshots threw |
| `TokenWorker` POSTed to a PUT-only route and forgave the 405 as "no push" | each language's tests prove only that it is self-consistent; nothing compared them. `tests/test_android_push_contract.py` now reads the Kotlin source in the always-on CI and compares **(verb, path) pairs** — a path-only check passes this exact bug |

Two lessons for the next port of this shape:

1. **Stand the platform up before the first delivery, not after a bug report.** The `:core`/`:app` split that makes the rules testable without an SDK is exactly what hides platform-runtime defects; the emulator is not polish, it is the only place that class is observable.
2. **A flag reached for to emulate another language is a smell.** Check what that language does *without* it.

Verified against the live prod Nous over the LAN: all 9 production surfaces
hydrate and render (3 heartbeat triage cards, 6 micro-apps including the F096
health trend report), connection chip **Live**, no logcat crash. 130 Android
tests; 45 push + 12 route + 5 contract tests green on real Postgres; the 245
existing A2UI tests unchanged.

## 13. Risks

| Risk | Mitigation |
|---|---|
| The native renderer drifts behind the web | prop-level manifest in required CI, fallback card |
| Duplicate alerts (Telegram + push) | accepted for the beta; §6.5 names the ack-based path |
| Out-of-order or lost FCM messages | tombstones, reconcile on hydration and after `onDeletedMessages`, `setTimeoutAfter`, TTL clamp |
| Anyone who can reach `/a2ui/*` can register an FCM token and receive every future alert | an alert carries fixed words, the card's id, kind, priority and expiry, never its title or text; the same audience can already read full surfaces, so what is exposed doesn't grow; what changes is persistence and channel. Bounded by the installation cap, the Telegram tripwire on each new installation, the list + delete endpoints, `/push/test` rate limiting and field escaping |
| Push payload passes through Google | an alert carries fixed words ("Nous needs an answer") and no title or text of the card |
| Malformed Firebase options crash on every start | validated on both server and app before caching; auto-init disabled |
| Backup or device transfer clones `installation_id` | `noBackupFilesDir` plus `dataExtractionRules` |
| JS vs JVM formatting differences | formatting rules in §3.2 with tests in `:core`; the device checklist for Intl |
| No Google Play services | foreground-only use; Settings says so |

## 14. Decisions

| # | Decision | Why |
|---|---|---|
| D1 | Kotlin + Compose | first-party Android stack; GenUI is not turnkey at A2UI v1.0 (F092 §12.0) |
| D2 | `:core` pure JVM | rules testable without an SDK |
| D3 | FCM data-only + runtime Firebase config | the app owns dismissal; one generic APK for a public repo |
| D4 | dismiss gated on an intent flag written at create | race-free by construction; answers F092's split-state objection |
| D5 | no Telegram fallback mode | FCM acceptance ≠ delivery; priority-2 safety |
| D6 | access over Tailscale (user decision) | no public exposure, no auth code, a real TLS certificate |
| D7 | beta signing key in secrets, never committed | public repo: a committed key lets anyone ship an "update" |
| D8 | prop-level manifest | a catalog change turns required CI red until the app acknowledges it |
| D9 | five-PR sequence | each PR reviewable; notifications never open onto fallbacks for templates |

## 15. Review log (rev 1 → rev 2)

| Reviewer | Verdict | Folded |
|---|---|---|
| Protocol/server | Approve with revisions | 2 P1, 9 P2, 4 P3: pushed_at race, Last-Event-ID trap, `/a2ui/call` body, three dismiss sites + `RETURNING`, `updated_at`, replacement never cancels, stamp hold, R5 precision, graph extraction, `gradlew` eol, 43 fixtures, R4/R7 precision, foreground double-notify |
| Android platform | Approve with revisions | 1 P1, 10 P2, 7 P3: local-network permission + cleartext, OkHttp timeouts, options validation + auto-init, `notifications_enabled`, reconcile + tombstones, backup/transfer, JDK 21 + Roborazzi record mode, declared test inputs, AGP 9 specifics, `gradlew` mode, signing via secrets, manifest checklist, freezer race, Worker details, versions |
| Devil's advocate | Approve with revisions | 2 P1, 12 P2, P3s: fallback removed, intent flag, tombstones/reconcile/dead-surface state, prop-level manifest in `ci.yml`, golden vectors + lock, formatting parity, meaningful smoke tests, PR sequence, SSE timeouts, warm resume, risk row + bounds, off-loop token mint, acceptance honesty, FCM error precision, 24 theme tokens, close-all and title rules, no exported scheme, single deregistration path |

**Overridden:**
- *Commit a throwaway debug keystore* (DA-11): overridden by the platform reviewer's public-repo argument (D7).
- *Extract the web graph layouts into a `.ts` module first:* rejected so the web stays untouched.
