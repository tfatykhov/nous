// F092: reactive surface store (Svelte 5 runes class, single instance).
//
// Components are a plain Record, NOT a Map — $state deep-proxies plain
// objects/arrays only, and a Record keeps the whole store JSON-serializable
// for snapshot hydration and test assertions.
//
// The store dedupes by seq: replay and live-tail legitimately overlap, and
// EventSource auto-reconnect can redeliver. Envelopes without a seq (direct
// snapshot application) pass `null` and always apply.

import { activityLabel, HOLD_WAIT_MS, pendingActionOf, pendingActivity, recomposedAfter, SEND_DELAY_MS } from './activity';
import type { Activity, ActivityKind, CardStep } from './activity';
import { absolute, getPointer, setPointer } from './pointer';

export interface A2uiComponent {
  id: string;
  component: string;
  [key: string]: unknown;
}

export interface SurfaceState {
  surfaceId: string;
  catalogId: string;
  components: Record<string, A2uiComponent>;
  dataModel: Record<string, unknown>;
  nonce: string;
  priority: number;
  /** F093 §3.2 — theme id stamped as data-theme on this surface's root, so
   * two apps in the switcher theme independently. Empty = nous-default. */
  theme: string;
  /** Human title, used to label this surface's switcher chip. Empty = fall
   * back to the curated kind label. */
  title: string;
}

export type Connection = 'connecting' | 'live' | 'resyncing' | 'error' | 'refused';

interface Envelope {
  version?: string;
  createSurface?: {
    surfaceId: string;
    catalogId?: string;
    components?: A2uiComponent[];
    dataModel?: Record<string, unknown>;
    metadata?: { extensions?: Record<string, unknown> };
  };
  updateComponents?: { surfaceId: string; components: A2uiComponent[] };
  updateDataModel?: { surfaceId: string; path?: string; value: unknown };
  deleteSurface?: { surfaceId: string };
}

/** What was typed on one card. A `secret` field (an obscured one) stays in memory only. */
type Typed = { nonce: string; fields: Record<string, { base: string; value: string; secret?: boolean }> };

// Signing in again reloads the page, so what was typed is kept for this tab.
const TYPED = 'nous.cards.typed';

function loadTyped(): Record<string, Typed> {
  try {
    return JSON.parse(sessionStorage.getItem(TYPED) ?? '{}');
  } catch {
    return {};
  }
}

export class SurfaceStore {
  pageNotice = $state('');
  surfaces = $state<Record<string, SurfaceState>>({});
  connection = $state<Connection>('connecting');
  /** Cards the last load could not fetch (not counting a gone card). */
  skipped = $state(0);
  /** F092.4: what a micro-app's footer has in flight, keyed by surface.
   * A Button's press is kept here too: one record, one press per card.
   * refresh / refine are synchronous transport calls the footer brackets
   * with beginActivity/endActivity; an agent action's activity is instead
   * derived from the server's /meta/pendingAction stamp (activity.ts), so
   * it survives a reload — this record only covers the POST itself. */
  activity = $state<Record<string, Activity>>({});
  doneAt = $state<Record<string, number>>({});
  lastWork = $state<Record<string, { label: string; startedAt: number }>>({});
  problems = $state<Record<string, string>>({});
  dismissed = $state<Record<string, string>>({});
  cardSteps = $state<Record<string, CardStep>>({});

  // A step may arrive from a new subscription. It never goes through apply/observe or the revision ledger.
  cardStep(event: CardStep): void {
    if (!event || typeof event.surfaceId !== 'string' || typeof event.taskId !== 'string') return;
    const id = event.surfaceId;
    const pending = pendingActionOf(this.surfaces[id]?.dataModel.meta);
    if (!pending || pending.key !== event.taskId) return;
    if (typeof event.step?.kind === 'string' && typeof event.step.label === 'string') this.cardSteps[id] = event;
    else delete this.cardSteps[id];
  }

  currentActivity(id: string, now: number): Activity | null {
    return this.activity[id] ?? pendingActivity(this.surfaces[id]?.dataModel.meta, now);
  }

  visibleActivity(id: string, now: number): Activity | null {
    const current = this.currentActivity(id, now);
    return current?.kind === 'send' && now - current.startedAt < SEND_DELAY_MS ? null : current;
  }

  dismissProblem(id: string): void {
    delete this.doneAt[id];
    delete this.problems[id];
    const meta = this.surfaces[id]?.dataModel.meta as Record<string, unknown> | undefined;
    this.dismissed[id] = String(meta?.actionError || pendingActionOf(meta)?.key || '');
  }

  /** The `at` (epoch ms) of the /meta/pendingAction stamp last observed
   * on each surface — the tap an agent action started from. Recorded and
   * resolved in observe() at envelope arrival, so completion is detected
   * whether or not the app is on screen: a successful action is delivered
   * as deleteSurface + createSurface for the same id (the header is
   * destroyed and remounted), and the user may have focused another
   * surface entirely. A bar mounted later only reads doneAt. */
  tappedAt = $state<Record<string, number>>({});
  /** Identity (subtask_id) of the latest /meta/pendingAction stamp
   * observed on each surface, recorded in apply() — so it does not depend
   * on which components are mounted — and never cleared when the stamp is
   * (only by reset). The footer compares it before and after its app.act
   * POST: a stamp seen since the tap already came, and may already have
   * gone. Identity, not `at`: stamps are second-precision, and an action
   * finishing plus a retap can land in the same server second. */
  stampSeen = $state<Record<string, string>>({});
  /** Which button of each group of sibling buttons (keyed by ButtonView)
   * shows its success notice: only the latest press, so Acknowledge then
   * Resolve on one finding does not leave two contradictory notices. */
  noticeOwner = $state<Record<string, string>>({});
  /** What the person changed on each card, as JSON, kept across a reload of
   * the card and of the page: `base` is the server's value when the first
   * edit began, so a field the server changed meanwhile is not overwritten.
   * Valid only for the nonce it was typed under (a new or replaced card has
   * a new one). */
  private typed = loadTyped();
  /** Highest seq seen — the resume point, NOT the dedupe test. */
  lastSeq = 0;
  /** Membership dedupe: seqs can legitimately arrive OUT OF ORDER (two
   * overlapping server transactions can commit 12 before 11), so a
   * monotonic watermark would drop 11 forever. Bounded by pruning below
   * the floor everything at/below which counts as seen. */
  private seenFloor = 0;
  private seen = new Set<number>();
  /** Per-surface snapshot watermarks: an envelope for surface S at
   * seq <= surfaceUpto[S] is already reflected in S's hydrated state
   * (the server reads state + watermark in one statement), so replaying
   * it would clobber input typed since hydration. */
  private surfaceUpto: Record<string, number> = {};

  private markSeen(seq: number): boolean {
    if (seq <= this.seenFloor || this.seen.has(seq)) return false;
    this.seen.add(seq);
    // Advance the floor ONLY through the contiguous prefix (codex P2):
    // jumping to min(seen) could hop a still-uncommitted lower seq and then
    // reject it forever. A persistent hole just lets the set grow — a few
    // thousand integers is nothing in a browser, and every stream error
    // re-hydrates anyway.
    while (this.seen.has(this.seenFloor + 1)) {
      this.seenFloor += 1;
      this.seen.delete(this.seenFloor);
    }
    return true;
  }

  /** Record a surface's snapshot watermark (from X-A2UI-Upto-Seq).
   *
   * Deliberately does NOT raise `lastSeq` (codex P1): the stream cursor
   * must stay at the INDEX watermark — a per-surface upto of 12 says
   * nothing about seq 11, which may be a create for a surface the index
   * missed. Uptos only SUPPRESS re-application in apply(); the stream
   * replays the in-between range and suppression handles the overlap. */
  setSurfaceUpto(surfaceId: string, uptoSeq: number): void {
    this.surfaceUpto[surfaceId] = Math.max(this.surfaceUpto[surfaceId] ?? 0, uptoSeq);
    // The watermark covers every seq at/below it — including a held
    // refresh's completion seq whose envelope this snapshot suppresses.
    this.settleModelHold(surfaceId);
  }

  private keepTyped(): void {
    const kept: Record<string, Typed> = {};
    for (const [id, { nonce, fields }] of Object.entries(this.typed)) {
      const open = Object.entries(fields).filter(([, f]) => !f.secret);
      if (open.length) kept[id] = { nonce, fields: Object.fromEntries(open) };
    }
    try {
      if (Object.keys(kept).length) sessionStorage.setItem(TYPED, JSON.stringify(kept));
      else sessionStorage.removeItem(TYPED);
    } catch {
      // no storage: a reload of the page loses it
    }
  }

  /** A person's edit of a field: write it, and note it for a reload. `secret`: never leaves the memory of this page. */
  edit(surfaceId: string, path: string, value: unknown, secret = false): void {
    const surface = this.surfaces[surfaceId];
    if (!surface) return;
    let t = this.typed[surfaceId];
    if (t?.nonce !== surface.nonce) t = this.typed[surfaceId] = { nonce: surface.nonce, fields: {} };
    const base = JSON.stringify(getPointer(surface.dataModel, path) ?? null);
    const before = t.fields[path];
    t.fields[path] = { base: before?.base ?? base, value: JSON.stringify(value), secret: secret || before?.secret };
    this.keepTyped();
    setPointer(surface.dataModel, path, value);
  }

  /** A card is answered: what was typed has been sent, do not bring it back. */
  clearTyped(surfaceId: string): void {
    delete this.typed[surfaceId];
    this.keepTyped();
  }

  private targetOf(envelope: Envelope): string | null {
    return (
      envelope.createSurface?.surfaceId ??
      envelope.updateComponents?.surfaceId ??
      envelope.updateDataModel?.surfaceId ??
      envelope.deleteSurface?.surfaceId ??
      null
    );
  }

  /** Apply one envelope; seq=null bypasses dedupe (snapshot hydration). */
  apply(seq: number | null, envelope: Envelope): void {
    if (seq !== null) {
      if (!this.markSeen(seq)) return;
      this.lastSeq = Math.max(this.lastSeq, seq);
      const target = this.targetOf(envelope);
      if (target !== null && seq <= (this.surfaceUpto[target] ?? 0)) {
        // Already reflected in this surface's snapshot — applying it again
        // would clobber local edits made since hydration (codex P2).
        return;
      }
      // A card came or was rebuilt. A changed value does not count.
      if (envelope.createSurface || envelope.updateComponents) this.movedAt = performance.now();
    }
    if (envelope.createSurface) {
      const cs = envelope.createSurface;
      const ext = cs.metadata?.extensions ?? {};
      const components: Record<string, A2uiComponent> = {};
      for (const comp of cs.components ?? []) components[comp.id] = comp;
      const nonce = String(ext['com_nous_nonce'] ?? '');
      // A snapshot counts unless it is the card already shown, or the first
      // one of a fresh page, where there was nothing to press.
      const fresh = this.movedAt === -Infinity && Object.keys(this.surfaces).length === 0;
      if (seq === null && !fresh && this.surfaces[cs.surfaceId]?.nonce !== nonce) {
        this.movedAt = performance.now();
      }
      const dataModel = (cs.dataModel ?? {}) as Record<string, unknown>;
      const t = this.typed[cs.surfaceId];
      if (t && nonce !== '' && t.nonce === nonce) {
        for (const [path, f] of Object.entries(t.fields)) {
          if (JSON.stringify(getPointer(dataModel, path) ?? null) === f.base) setPointer(dataModel, path, JSON.parse(f.value));
          else delete t.fields[path]; // the server's value stands: the next edit starts from it
        }
        this.keepTyped();
      } else this.clearTyped(cs.surfaceId);
      this.surfaces[cs.surfaceId] = {
        surfaceId: cs.surfaceId,
        catalogId: cs.catalogId ?? '',
        components,
        dataModel,
        nonce,
        priority: Number(ext['com_nous_priority'] ?? 0),
        theme: String(ext['com_nous_theme'] ?? ''),
        title: String(ext['com_nous_title'] ?? ''),
      };
      this.observe(cs.surfaceId, seq);
    } else if (envelope.updateComponents) {
      const uc = envelope.updateComponents;
      const surface = this.surfaces[uc.surfaceId];
      if (!surface) return;
      for (const comp of uc.components) surface.components[comp.id] = comp;
    } else if (envelope.updateDataModel) {
      const ud = envelope.updateDataModel;
      const surface = this.surfaces[ud.surfaceId];
      if (!surface) return;
      if (ud.path === undefined || ud.path === '' || ud.path === '/') {
        surface.dataModel = (ud.value ?? {}) as Record<string, unknown>;
      } else {
        setPointer(surface.dataModel, ud.path, ud.value);
      }
      // A typed field that this wrote over: as above, the next edit starts from the server's value.
      const t = this.typed[ud.surfaceId];
      const written = absolute(ud.path ?? '', null) + '/';
      for (const path of Object.keys(t?.fields ?? {})) {
        if (written === '//' || written.startsWith(path + '/') || (path + '/').startsWith(written)) delete t.fields[path];
      }
      if (t) this.keepTyped();
      this.observe(ud.surfaceId, seq);
    } else if (envelope.deleteSurface) {
      // It was on the page, so the cards below it move up.
      if (this.surfaces[envelope.deleteSurface.surfaceId]) this.movedAt = performance.now();
      delete this.surfaces[envelope.deleteSurface.surfaceId];
      this.clearTyped(envelope.deleteSurface.surfaceId);
      // A removed surface has nothing in flight any more: the record ends
      // HERE, not in a footer's teardown — the deletion can arrive while
      // the user is on another surface and no footer is mounted, and a
      // record left behind would lock the replacement until a POST that
      // may never settle. tappedAt/doneAt stay: a replacement's
      // createSurface follows this and resolves them (observe).
      delete this.activity[envelope.deleteSurface.surfaceId];
      delete this.cardSteps[envelope.deleteSurface.surfaceId];
      delete this.problems[envelope.deleteSurface.surfaceId];
    }
  }

  /** Runs after every envelope that can change a surface's data model —
   * the one place the model's transitions are read, whether or not any
   * component is mounted. `seq` is the applied envelope's outbox seq (null
   * for a hydration snapshot), recorded on the surface's activity record so
   * a refresh / refine hold can require its EXACT completion seq.
   * - A stamp present: remember it (stampSeen: its identity, tappedAt:
   *   the tap the action started from), and a NEWLY seen stamp ends a
   *   record held for it.
   * - No stamp but a remembered tap: the action is over one way or the
   *   other. It COMPLETED only if the app was recomposed after the tap
   *   (recomposedAfter: the failure watcher clears the stamp and writes
   *   actionError without moving composedAt); doneAt carries the ARRIVAL
   *   time, so a bar mounted long after cannot flash for it.
   * - A record held for its model update: the surface now exists and its
   *   completion seq was applied, or a watermark covers it
   *   (settleModelHold) — the last patch has landed, the record ends as a
   *   success. */
  private observe(surfaceId: string, seq: number | null = null): void {
    const meta = (this.surfaces[surfaceId]?.dataModel as Record<string, unknown> | undefined)?.meta as
      | Record<string, unknown>
      | undefined;
    const record = this.activity[surfaceId];
    if (seq !== null) record?.applied?.push(seq);
    const p = pendingActionOf(meta);
    if (p) {
      if (this.stampSeen[surfaceId] !== p.key) {
        this.stampSeen[surfaceId] = p.key;
        this.lastWork[surfaceId] = { label: p.label, startedAt: Date.parse(p.at) };
        delete this.doneAt[surfaceId];
        delete this.cardSteps[surfaceId];
        delete this.problems[surfaceId];
        delete this.dismissed[surfaceId];
        if (record?.holdFor === 'stamp') this.endActivity(surfaceId, false);
      }
      const at = Date.parse(p.at);
      if (Number.isFinite(at)) this.tappedAt[surfaceId] = at;
    } else {
      delete this.cardSteps[surfaceId];
      const tapped = this.tappedAt[surfaceId];
      if (tapped !== undefined) {
        delete this.tappedAt[surfaceId];
        const composedAt = meta?.composedAt;
        if (typeof composedAt === 'string' && recomposedAfter(composedAt, tapped)) {
          delete this.problems[surfaceId];
          this.doneAt[surfaceId] = Date.now();
        }
      }
    }
    this.settleModelHold(surfaceId);
  }

  private settleModelHold(surfaceId: string): void {
    const record = this.activity[surfaceId];
    if (record?.holdFor === 'model' && this.modelArrived(surfaceId, record)) {
      this.endActivity(surfaceId, true);
    }
  }

  /** Hydration-first reconnect: drop local surfaces the index no longer lists. What was typed on one stays while the
   * index is `partial`: such a one does not say that a card is gone. */
  pruneAbsent(liveIds: Set<string>, partial = false): void {
    for (const id of Object.keys(this.surfaces)) {
      if (!liveIds.has(id)) {
        delete this.surfaces[id];
        delete this.surfaceUpto[id];
        delete this.activity[id];
        delete this.cardSteps[id];
        delete this.problems[id];
        this.movedAt = performance.now();
      }
    }
    for (const id of partial ? [] : Object.keys(this.typed)) if (!liveIds.has(id)) this.clearTyped(id);
  }

  /** When a card was last rebuilt or the list of cards last moved, on the
   * clock that is never set back. One time for all cards: a press on one
   * card also waits when another one changed. */
  private movedAt = -Infinity;

  /** The page itself moved its cards, as the chat does when it follows new text. */
  moved(): void {
    this.movedAt = performance.now();
  }

  /** What a press hears for half a second after that, else ''. It is not
   * sent then: the person looks at the card as it is now and presses again. */
  justMoved(): string {
    return performance.now() - this.movedAt < 500
      ? 'The page just changed. Check it and press again.'
      : '';
  }

  /**
   * Mark everything at/below the hydration watermark as delivered (codex
   * P2): snapshots already contain those envelopes' effects. Without this,
   * a long-lived connection to a DB with history sits above a permanent
   * hole — the contiguous-prefix loop can never advance and `seen` grows
   * with every future event.
   */
  setDeliveredFloor(seq: number): void {
    if (seq <= this.seenFloor) return;
    this.seenFloor = seq;
    this.lastSeq = Math.max(this.lastSeq, seq);
    this.seen = new Set([...this.seen].filter((s) => s > seq));
  }

  private activitySeq = 0;

  /** Returns the record's token; pass it to endActivityIf to release only
   *  this record. */
  beginActivity(surfaceId: string, kind: ActivityKind, id: string, label?: string): number {
    const token = ++this.activitySeq;
    this.dismissProblem(surfaceId);
    this.activity[surfaceId] = {
      kind,
      id,
      startedAt: Date.now(),
      label: activityLabel(kind, label),
      token,
      stampSeenBefore: this.stampSeen[surfaceId],
      applied: [],
    };
    return token;
  }

  /** End the surface's activity only if it is still the record `token`
   *  identifies. */
  endActivityIf(surfaceId: string, token: number, ok: boolean, problem = ''): void {
    if (this.activity[surfaceId]?.token !== token) return;
    if (problem) this.problems[surfaceId] = problem;
    this.endActivity(surfaceId, ok);
  }

  /** The app.act POST succeeded. If a stamp has been observed since the
   *  record began, it already came — and may already have gone (the
   *  failure watcher can clear it before a slow response lands) — so the
   *  record ends now; otherwise it is held for the stamp (observe() ends
   *  it on arrival or timeout). Returns whether it is
   *  held; false also when the record is no longer `token`. */
  holdForStamp(surfaceId: string, token: number): boolean {
    const a = this.activity[surfaceId];
    if (a?.token !== token) return false;
    if (this.stampSeen[surfaceId] !== a.stampSeenBefore) {
      this.endActivity(surfaceId, false);
      return false;
    }
    a.holdSince = Date.now();
    a.holdFor = 'stamp';
    this.releaseIfMissing(surfaceId, token);
    return true;
  }

  /** A refresh / refine call succeeded over HTTP, naming `seq` — the outbox
   *  seq of its last envelope (responseSeq). If that envelope has already
   *  been applied (the stream can beat the response) the update is on
   *  screen and the record ends as a success now, otherwise it is held for
   *  it. Same contract as holdForStamp. Without a seq the record can only
   *  time out: bounded busy, never a claimed success. */
  holdForModel(surfaceId: string, token: number, seq: number | undefined): boolean {
    const a = this.activity[surfaceId];
    if (a?.token !== token) return false;
    a.seq = seq;
    if (this.modelArrived(surfaceId, a)) {
      this.endActivity(surfaceId, true);
      return false;
    }
    a.holdSince = Date.now();
    a.holdFor = 'model';
    this.releaseIfMissing(surfaceId, token);
    return true;
  }

  private releaseIfMissing(id: string, token: number): void {
    // The card can be off screen when the promised update times out.
    setTimeout(() => this.endActivityIf(id, token, false, 'No update came'), HOLD_WAIT_MS);
  }

  /** Has the update `a`'s response promised landed? Exactly when the
   *  surface exists locally and the response's completion seq was APPLIED
   *  to it since the record began, or the watermark of the snapshot that
   *  hydrated it covers that seq (a reconnect after the server committed
   *  the refresh — the snapshot carries the data under the same
   *  second-precision composedAt and suppresses the envelope, so no value
   *  comparison could ever say so). Not "a higher seq has been seen":
   *  delivery is unordered across processes, so an unrelated later event
   *  must not complete a refresh whose own envelope is still missing.
   *  Mid-resync the surface is gone until its snapshot hydrates; nothing
   *  can have arrived on a model the client does not hold, so the record
   *  stays held and is re-checked as the snapshot and its watermark land. */
  private modelArrived(surfaceId: string, a: Activity): boolean {
    if (this.surfaces[surfaceId] === undefined || a.seq === undefined) return false;
    return a.seq <= (this.surfaceUpto[surfaceId] ?? 0) || (a.applied?.includes(a.seq) ?? false);
  }

  endActivity(surfaceId: string, ok: boolean): void {
    const current = this.activity[surfaceId];
    delete this.activity[surfaceId];
    if (current && (ok || this.problems[surfaceId])) {
      this.lastWork[surfaceId] = { label: activityLabel(current.kind, current.label), startedAt: current.startedAt };
      if (ok) this.doneAt[surfaceId] = Date.now();
    }
  }

  /** Success reached by another route (an agent action's recompose). */
  markDone(surfaceId: string): void {
    this.doneAt[surfaceId] = Date.now();
  }

  /** Everything, including transient activity — a fresh start (tests). */
  reset(): void {
    this.pageNotice = '';
    this.resync();
    this.movedAt = -Infinity;
    this.activity = {};
    this.doneAt = {};
    this.lastWork = {};
    this.problems = {};
    this.dismissed = {};
    this.tappedAt = {};
    this.stampSeen = {};
    this.noticeOwner = {};
    this.typed = {};
    this.keepTyped();
  }

  /** A server-forced resync (control: resync) or reconnect: the surfaces
   * and the stream bookkeeping start over from the index + snapshots, but
   * what is IN FLIGHT does not — a refresh, refine or agent-action POST
   * still running keeps its record, so the rehydrated copy of the same
   * surface mounts locked and the response can still finish the record it
   * began (by token). pruneAbsent drops records for surfaces the index no
   * longer lists. */
  resync(): void {
    this.cardSteps = {};
    this.surfaces = {};
    this.movedAt = performance.now();
    this.lastSeq = 0;
    this.seenFloor = 0;
    this.seen = new Set();
    this.surfaceUpto = {};
  }

  /** The live surface of that id. Ids come from the server, so one that an object has by birth finds nothing. */
  find(id: string): SurfaceState | undefined {
    const found = this.surfaces[id]; // read first: this is what a view follows, also for a card that is not there yet
    return Object.hasOwn(this.surfaces, id) ? found : undefined;
  }

  /** Feed order: priority desc, then surface age via insertion order. */
  ordered(): SurfaceState[] {
    return Object.values(this.surfaces).sort((a, b) => b.priority - a.priority);
  }
}

export const store = new SurfaceStore();
