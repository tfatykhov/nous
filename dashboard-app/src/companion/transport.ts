// F092: companion transport — hydration-first connect, resumable SSE, and
// the action POST path.
//
// Reconnect protocol (zombie-surface fix from the plan review): on EVERY
// connect — cold start, manual reconnect, or server-forced resync — first
// fetch the live index, drop local surfaces not in it, hydrate missing ones
// from snapshots, and only then open the stream from the index's latest_seq.
// A live-filtered replay alone would drop the deleteSurface teardown for a
// surface that resolved while we were offline.
//
// EventSource is never constructed at module scope and is injectable: jsdom
// has no EventSource, so tests inject a fake stream factory and drive
// events synchronously.

import { store } from './store.svelte';
import type { CardStep } from './activity';

export interface StreamHandlers {
  onA2ui(seq: number | null, envelope: unknown): void;
  onCardStep(data: CardStep): void;
  onControl(data: { type: string }): void;
  onError(): void;
  /** Fires when the SSE connection actually OPENS — construction is not
   * connection (codex round 6): the partial-index re-hydration must wait
   * for proof of connectivity, not for the constructor returning. */
  onOpen(): void;
}

export interface A2uiStream {
  close(): void;
}

export type StreamFactory = (url: string, handlers: StreamHandlers) => A2uiStream;

const defaultStreamFactory: StreamFactory = (url, handlers) => {
  const es = new EventSource(url);
  es.addEventListener('a2ui', (e: MessageEvent) => {
    const seq = e.lastEventId ? Number(e.lastEventId) : null;
    handlers.onA2ui(seq, JSON.parse(e.data));
  });
  es.addEventListener('cardStep', (e: MessageEvent) => handlers.onCardStep(JSON.parse(e.data)));
  es.addEventListener('control', (e: MessageEvent) => {
    handlers.onControl(JSON.parse(e.data));
  });
  es.onerror = () => handlers.onError();
  es.onopen = () => handlers.onOpen();
  return { close: () => es.close() };
};

/** The server (401/403) or a login page in between (a redirect, or HTML where
 * JSON belongs) did not let this page read. Not "offline", not "empty". */
class Refused extends Error {}

function isRefusal(res: Response): boolean {
  const html = /text\/html/i.test(res.headers.get('content-type') ?? '');
  // The reads ask for redirects by hand, so one to a login page on another address shows as `opaqueredirect`.
  const sentAway = res.redirected || res.type === 'opaqueredirect';
  return res.status === 401 || res.status === 403 || sentAway || (res.ok && html);
}

function checkAnswer(res: Response, what: string): void {
  if (isRefusal(res)) throw new Refused(`refused: ${what}`);
  if (!res.ok) throw new Error(`HTTP ${res.status} for ${what}`);
}

export interface TransportOptions {
  streamFactory?: StreamFactory;
  fetchImpl?: typeof fetch;
  /** Base backoff in ms between full reconnect cycles. */
  backoffMs?: number;
}

/** What a press hears while the stream is not open. The card on screen may be
 * out of date then, so nothing is sent. The controls keep their look: a
 * reconnect mostly takes a moment, and all of them would flicker. */
const NOT_CONNECTED =
  'Not sent: the page is offline, so this card may be out of date. Press again when the connection is back.';

export class Transport {
  private streamFactory: StreamFactory;
  private fetchImpl: typeof fetch;
  private backoffMs: number;
  private stream: A2uiStream | null = null;
  private stopped = false;
  private attempt = 0;
  private round = 0; // which cycle is current: one that began later has asked for every card itself
  private timer: ReturnType<typeof setTimeout> | undefined; // the next cycle: never more than one waits
  private received = 0; // envelopes of the stream, also one that comes late with a lower seq
  // One partial-triggered refresh at a time: a partial index means the SW
  // served its degraded offline warm, and the stream opening proves the
  // network is back — but if the refreshed index is somehow partial again,
  // looping cycles would hammer the server for nothing.
  private partialRetried = false;

  constructor(opts: TransportOptions = {}) {
    this.streamFactory = opts.streamFactory ?? defaultStreamFactory;
    this.fetchImpl = opts.fetchImpl ?? ((...args) => fetch(...args));
    this.backoffMs = opts.backoffMs ?? 2000;
  }

  async connect(): Promise<void> {
    this.stopped = false;
    await this.cycle();
  }

  stop(): void {
    this.stopped = true;
    clearTimeout(this.timer);
    this.stream?.close();
    this.stream = null;
  }

  private async cycle(): Promise<void> {
    if (this.stopped) return;
    clearTimeout(this.timer);
    const round = ++this.round;
    const current = () => !this.stopped && round === this.round;
    this.stream?.close();
    this.stream = null;
    // A refusal stays on screen through the retries; only an answer clears it.
    if (store.connection !== 'refused') store.connection = this.attempt === 0 ? 'connecting' : 'resyncing';
    try {
      // 1. Hydrate the live index; prune anything the server no longer lists.
      const index = (await this.getJson('/a2ui/surfaces')) as {
        latest_seq: number;
        // Set by the service worker's install warmer when its offline warm
        // could not store every snapshot — the index deliberately lists
        // only what IS cached (F092 Phase 4, codex rounds 2-4).
        partial?: boolean;
        surfaces: { surface_id: string }[];
      };
      if (!current()) return;
      if (store.connection === 'refused') store.connection = 'resyncing';
      const liveIds = new Set(index.surfaces.map((s) => s.surface_id));
      store.pruneAbsent(liveIds, index.partial === true);
      // 2. Snapshot every live surface.
      const skipped: string[] = [];
      for (const { surface_id } of index.surfaces) if (!(await this.load(surface_id, current))) skipped.push(surface_id);
      if (!current()) return; // a later cycle opens its own stream
      // The version from before may be out of date: no button of it may be pressed once the page is live again.
      for (const id of skipped) liveIds.delete(id);
      store.pruneAbsent(liveIds, true); // true: what was typed stays for when the card is back
      store.skipped = skipped.length;
      store.setDeliveredFloor(index.latest_seq);
      // 3. Tail the stream from the index watermark.
      const wasPartial = index.partial === true;
      if (!wasPartial) this.partialRetried = false;
      this.stream = this.streamFactory(`/a2ui/stream?since=${store.lastSeq}`, {
        onA2ui: (seq, envelope) => {
          this.received++;
          store.apply(seq, envelope as never);
        },
        onCardStep: (data) => store.cardStep(data),
        onControl: (data) => {
          if (data.type === 'resync') void this.reconnect();
        },
        onOpen: () => {
          // Live, and the backoff reset, only once the socket OPENS (#660):
          // set at construction, an endpoint that never opens showed the
          // hydrated snapshots as live, and every cycle reset the attempt
          // that onError had just grown, pinning the backoff at tier one.
          store.connection = 'live';
          this.attempt = 0;
          if (wasPartial && !this.partialRetried) {
            // The index came from the SW's degraded offline warm, and the
            // stream OPENING (not merely constructing — codex round 6) is
            // the proof the network is back. Re-hydrate once: network-
            // first fetches the live full index, restoring the surfaces
            // the warm omitted; a replay-window overflow is not a
            // deterministic substitute (codex round 4).
            this.partialRetried = true;
            void this.cycle();
          }
        },
        onError: () => {
          // NEVER let EventSource auto-reconnect (codex P1): its
          // Last-Event-ID resume treats the highest seen seq as a
          // contiguous floor, so a later-committing LOWER seq that was
          // in flight when the connection dropped would be skipped by
          // both replay and the delivered-set floor. Every stream error
          // instead closes the source and re-enters the hydration-first
          // cycle, which re-fetches the live index and snapshots — the
          // one path that is always correct. (This also caps the
          // oauth2-proxy expired-session case, where auto-reconnect
          // would chase a login redirect forever.)
          store.connection = 'error';
          store.cardSteps = {};
          this.stream?.close();
          this.stream = null;
          this.cycleLater();
        },
      });
      void this.askAgain(skipped, current);
    } catch (err) {
      if (!current()) return;
      store.skipped = 0; // the count belongs to a round that ended
      if (err instanceof Refused) {
        // Cards from before the refusal are not current: drop them, as a
        // resync does; the next answered cycle rehydrates them.
        store.resync();
        store.connection = 'refused';
      } else if (store.connection !== 'refused') store.connection = 'error'; // no answer does not take a refusal back
      this.cycleLater();
    }
  }

  private cycleLater(): void {
    this.attempt += 1;
    if (!this.stopped) this.timer = setTimeout(() => void this.cycle(), this.pause(this.attempt));
  }

  private pause(attempt: number): number {
    return Math.min(this.backoffMs * 2 ** Math.min(attempt, 4), 30000);
  }

  /** Load one card (a full createSurface envelope), or drop one that is gone; false: it has to be asked for again. */
  private async load(surfaceId: string, wanted: () => boolean): Promise<boolean> {
    const res = await this.fetchImpl(`/a2ui/surfaces/${encodeURIComponent(surfaceId)}`, { redirect: 'manual' });
    // A refused page (checkAnswer) ends the round; a card that is bad on its own does not.
    if (!res.ok && !isRefusal(res)) {
      if (res.status !== 404 || !wanted()) return false;
      store.apply(null, { deleteSurface: { surfaceId } });
      return true;
    }
    checkAnswer(res, `surface ${surfaceId}`);
    const snapshot = await res.json();
    if (!wanted()) return false;
    // The X-A2UI-Upto-Seq header is the surface's own watermark, read in
    // the same DB statement as its state — envelopes at/below it must
    // never be re-applied over local edits (codex P2).
    const upto = Number(res.headers.get('x-a2ui-upto-seq') ?? 0);
    // Re-applying createSurface for an existing surface replaces it —
    // idempotent by construction.
    store.apply(null, snapshot as never);
    if (upto > 0) store.setSurfaceUpto(surfaceId, upto);
    return true;
  }

  /** Ask again for the cards that could not be loaded, beside the open stream, until each is there or gone. */
  private async askAgain(ids: string[], current: () => boolean): Promise<void> {
    for (let n = 1; ids.length > 0; n++) {
      await new Promise((resolve) => setTimeout(resolve, this.pause(n)));
      const left: string[] = [];
      for (const id of ids) {
        if (!current()) return;
        const received = this.received;
        try {
          // A change that came on the stream meanwhile may be missing in this copy, and found no card: take the next one.
          if (!(await this.load(id, () => current() && received === this.received))) left.push(id);
        } catch (err) {
          if (err instanceof Refused) return void (current() && this.cycle()); // a new round says what the page is
          left.push(id);
        }
      }
      if (!current()) return;
      ids = left;
      store.skipped = ids.length;
    }
  }

  private async reconnect(): Promise<void> {
    // resync, not reset: a call still in flight keeps its activity record
    // across the rehydration (F092.4) — pruneAbsent in cycle() drops the
    // records of surfaces the index no longer lists.
    store.resync();
    await this.cycle();
  }

  private async getJson(path: string): Promise<unknown> {
    const res = await this.fetchImpl(path, { redirect: 'manual' });
    checkAnswer(res, path);
    return res.json();
  }

  /**
   * POST a user action. Returns {ok, message} — a rejection resolves (not
   * throws) so callers paint it inline; the surface stays interactive.
   */
  async postAction(
    surfaceId: string,
    name: string,
    sourceComponentId: string,
    context: Record<string, unknown>,
  ): Promise<{ ok: boolean; message: string; resolved?: boolean }> {
    if (store.connection !== 'live') return { ok: false, message: NOT_CONNECTED };
    const surface = store.surfaces[surfaceId];
    const body = {
      version: 'v1.0',
      action: {
        name,
        surfaceId,
        sourceComponentId,
        timestamp: new Date().toISOString(),
        context,
        metadata: { extensions: { com_nous_nonce: surface?.nonce ?? '' } },
      },
      // sendDataModel: every surface we create sets it, so attach the model.
      a2uiRendererDataModel: {
        version: 'v1.0',
        surfaces: { [surfaceId]: surface?.dataModel ?? {} },
      },
    };
    // The card takes no other press until this one is answered, so the wait has an end.
    const limit = AbortSignal.timeout(60_000);
    try {
      const res = await this.fetchImpl('/a2ui/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: limit,
      });
      const payload = (await res.json()) as {
        ok?: boolean;
        message?: string;
        resolved?: boolean;
        error?: { message?: string };
      };
      if (!res.ok) {
        return { ok: false, message: payload.error?.message ?? `HTTP ${res.status}` };
      }
      store.clearTyped(surfaceId);
      return { ok: true, message: payload.message ?? '', resolved: payload.resolved };
    } catch (err) {
      // The server may have acted all the same.
      if (limit.aborted) return { ok: false, message: 'No answer came back. Check the card before trying again.' };
      return { ok: false, message: err instanceof Error ? err.message : 'network error' };
    }
  }

  /**
   * POST a callAgentFunction RPC. Spec's HTTP request-response pattern: the
   * agentFunctionResponse envelope rides back in the HTTP response body, so
   * there is no functionCallId correlation over SSE. Errors resolve (not
   * throw) so callers paint them inline.
   */
  async callAgentFunction(
    surfaceId: string,
    call: string,
    args: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<{ ok: boolean; value?: unknown; message: string; status?: number }> {
    if (store.connection !== 'live') return { ok: false, message: NOT_CONNECTED };
    const surface = store.surfaces[surfaceId];
    const body = {
      version: 'v1.0',
      callAgentFunction: {
        surfaceId,
        functionCallId: `fc-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        callFunction: { call, args },
      },
      metadata: { extensions: { com_nous_nonce: surface?.nonce ?? '' } },
    };
    try {
      const res = await this.fetchImpl('/a2ui/call', {
        signal,
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (call === 'app.query' && !res.ok) return { ok: false, status: res.status, message: 'Query failed' };
      const payload = (await res.json()) as {
        agentFunctionResponse?: { value?: unknown; error?: { message?: string } };
      };
      const afr = payload.agentFunctionResponse;
      if (!res.ok || afr?.error) {
        return { ok: false, message: afr?.error?.message ?? `HTTP ${res.status}` };
      }
      return { ok: true, value: afr?.value, message: '' };
    } catch (err) {
      return { ok: false, message: err instanceof Error ? err.message : 'network error' };
    }
  }
}

export const transport = new Transport();
