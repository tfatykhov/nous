import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { Transport, type StreamFactory, type StreamHandlers } from './transport';
import { store } from './store.svelte';

// Transport talks to the MODULE-SINGLETON store, so every test resets it.
// EventSource and fetch are both injected: jsdom has no EventSource, and a
// fake fetch lets the whole connect cycle resolve without timers. Note the
// success path schedules nothing — only the catch arms a backoff setTimeout,
// so these tests never leave a pending timer behind.

interface FakeResponse {
  ok: boolean;
  status: number;
  json: () => Promise<unknown>;
  headers: { get: (name: string) => string | null };
}

function response(body: unknown, status = 200, headers: Record<string, string> = {}): FakeResponse {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    headers: { get: (name: string) => headers[name.toLowerCase()] ?? null },
  };
}

function fakeFetch(handler: (url: string, init?: RequestInit) => FakeResponse) {
  const calls: { url: string; init?: RequestInit }[] = [];
  const impl = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    return Promise.resolve(handler(url, init) as unknown as Response);
  }) as typeof fetch;
  return { impl, calls };
}

function fakeStream() {
  const opened: string[] = [];
  const state: { handlers: StreamHandlers | null; closed: number } = { handlers: null, closed: 0 };
  const factory: StreamFactory = (url, handlers) => {
    opened.push(url);
    state.handlers = handlers;
    return {
      close: () => {
        state.closed += 1;
      },
    };
  };
  return { factory, opened, state };
}

function createEnvelope(surfaceId: string, nonce = 'nonce-' + surfaceId, priority = 0) {
  return {
    version: 'v1.0',
    createSurface: {
      surfaceId,
      catalogId: 'https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json',
      sendDataModel: true,
      metadata: { extensions: { com_nous_nonce: nonce, com_nous_priority: priority } },
      components: [{ id: 'root', component: 'Text', text: surfaceId }],
      dataModel: { formData: { choice: 'yes' } },
    },
  };
}

/** Let queued microtasks and 0ms macrotasks settle (reconnect is fire-and-forget). */
async function flush(): Promise<void> {
  for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
}

let active: Transport | null = null;

beforeEach(() => {
  store.reset();
  store.connection = 'connecting';
});

afterEach(() => {
  active?.stop();
  active = null;
});

describe('Transport — hydration-first connect', () => {
  it('routes card steps outside the revision stream and forgets them on disconnect', async () => {
    const stream = fakeStream();
    const { impl } = fakeFetch(() => response({ latest_seq: 0, surfaces: [] }));
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
    const surface = createEnvelope('card');
    const pendingAction = { id: 'check', at: new Date().toISOString(), subtask_id: 'task' };
    Object.assign(surface.createSurface.dataModel, { meta: { pendingAction } });
    const events = stream.state.handlers!;
    events.onA2ui(1, surface);
    events.onCardStep({ surfaceId: 'card', taskId: 'task', step: { kind: 'search', label: 'Searching the web' } });
    expect(store.cardSteps.card.step?.kind).toBe('search');
    expect(store.lastSeq).toBe(1);
    events.onError();
    expect(store.cardSteps.card).toBeUndefined();
    expect(store.currentActivity('card', Date.now())?.kind).toBe('act');
  });

  it('prunes a local surface the live index no longer lists (zombie surface)', async () => {
    // The regression this exists for: we go offline, the surface resolves and
    // is deleted server-side, and the deleteSurface envelope ages out of the
    // replay window. A live-filtered replay alone would leave it on screen.
    store.apply(null, createEnvelope('zombie'));
    expect(store.surfaces.zombie).toBeDefined();

    const stream = fakeStream();
    const { impl, calls } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces') return response({ latest_seq: 5, surfaces: [{ surface_id: 'live1' }] });
      if (url === '/a2ui/surfaces/live1') return response(createEnvelope('live1'));
      throw new Error('unexpected url ' + url);
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();

    expect(store.surfaces.zombie).toBeUndefined();
    expect(store.surfaces.live1).toBeDefined();
    expect(calls[0].url).toBe('/a2ui/surfaces');
  });

  it('applies every listed surface snapshot before opening the stream', async () => {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces')
        return response({
          latest_seq: 12,
          surfaces: [{ surface_id: 'a' }, { surface_id: 'b' }],
        });
      if (url === '/a2ui/surfaces/a') return response(createEnvelope('a', 'na', 2));
      if (url === '/a2ui/surfaces/b') return response(createEnvelope('b', 'nb', 0));
      throw new Error('unexpected url ' + url);
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();

    expect(Object.keys(store.surfaces).sort()).toEqual(['a', 'b']);
    expect(store.surfaces.a.components.root.text).toBe('a');
    expect(store.surfaces.a.nonce).toBe('na');
    expect(store.surfaces.a.priority).toBe(2);
    stream.state.handlers!.onOpen();
    expect(store.connection).toBe('live');
  });

  it('opens the stream at the index watermark', async () => {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces' ? response({ latest_seq: 42, surfaces: [] }) : response({}),
    );
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();

    expect(stream.opened).toEqual(['/a2ui/stream?since=42']);
    expect(store.lastSeq).toBe(42);
  });

  it('URL-encodes surface ids in the snapshot request', async () => {
    const stream = fakeStream();
    const { impl, calls } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces') return response({ latest_seq: 1, surfaces: [{ surface_id: 'a/b c' }] });
      return response(createEnvelope('a/b c'));
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();

    expect(calls[1].url).toBe('/a2ui/surfaces/' + encodeURIComponent('a/b c'));
  });

  it('applies live envelopes arriving on the stream', async () => {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces' ? response({ latest_seq: 3, surfaces: [] }) : response({}),
    );
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();

    stream.state.handlers!.onA2ui(4, createEnvelope('pushed'));
    expect(store.surfaces.pushed).toBeDefined();
    expect(store.lastSeq).toBe(4);
  });

  it('marks the connection errored when the stream reports an error', async () => {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces' ? response({ latest_seq: 0, surfaces: [] }) : response({}),
    );
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
    stream.state.handlers!.onError();
    expect(store.connection).toBe('error');
  });
});

describe('Transport — stream errors re-enter hydration', () => {
  // Every stream error closes the source and re-runs the hydration-first
  // cycle (codex P1): EventSource's own Last-Event-ID resume treats the
  // highest seen seq as a contiguous floor, so a later-committing LOWER seq
  // in flight at disconnect would be lost by an auto-reconnect. Hydration
  // is the one always-correct path (and it also caps the oauth2-proxy
  // login-redirect retry loop).
  function connected(backoffMs = 0) {
    const stream = fakeStream();
    const counts = { index: 0 };
    const { impl } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces') {
        counts.index += 1;
        return response({ latest_seq: 1, surfaces: [] });
      }
      return response({});
    });
    return { stream, counts, transport: new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs }) };
  }

  it('closes the stream and re-hydrates on the FIRST error', async () => {
    const { stream, counts, transport } = connected();
    active = transport;
    await transport.connect();
    expect(counts.index).toBe(1);

    stream.state.handlers!.onError();
    await flush();

    expect(stream.state.closed).toBeGreaterThanOrEqual(1);
    expect(counts.index).toBe(2);
  });
});

describe('Transport — live only once the stream opens (#660)', () => {
  // Construction is not connection: a stream endpoint that never opens
  // (proxy refusing streaming, expired-session redirect) must not show the
  // hydrated snapshots as live, and must not reset the reconnect backoff.
  function connected(backoffMs = 0) {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces' ? response({ latest_seq: 1, surfaces: [] }) : response({}),
    );
    return { stream, transport: new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs }) };
  }

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('is not live until the stream opens', async () => {
    const { stream, transport } = connected();
    active = transport;
    await transport.connect();
    expect(store.connection).toBe('connecting');

    stream.state.handlers!.onOpen();
    expect(store.connection).toBe('live');
  });

  it('backs off further on each consecutive error, and an open resets it', async () => {
    vi.useFakeTimers();
    const timer = vi.spyOn(globalThis, 'setTimeout');
    const { stream, transport } = connected(1000);
    active = transport;
    await transport.connect();

    for (let i = 0; i < 3; i++) {
      stream.state.handlers!.onError();
      // Fire the scheduled reconnect; the new cycle constructs a stream
      // that never opens.
      await vi.advanceTimersByTimeAsync(30000);
    }
    expect(timer.mock.calls.map((c) => c[1])).toEqual([2000, 4000, 8000]);

    stream.state.handlers!.onOpen();
    stream.state.handlers!.onError();
    expect(timer.mock.calls.at(-1)![1]).toBe(2000);
  });
});

describe('Transport — control: resync', () => {
  it('resets the store and re-hydrates from scratch', async () => {
    const stream = fakeStream();
    let listed = [{ surface_id: 'first' }];
    const { impl } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces') return response({ latest_seq: 7, surfaces: listed });
      const id = url.slice('/a2ui/surfaces/'.length);
      return response(createEnvelope(decodeURIComponent(id)));
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
    expect(store.surfaces.first).toBeDefined();

    // Server forces a resync; meanwhile the surface set changed entirely.
    listed = [{ surface_id: 'second' }];
    stream.state.handlers!.onControl({ type: 'resync' });
    await flush();

    expect(store.surfaces.first).toBeUndefined();
    expect(store.surfaces.second).toBeDefined();
    expect(stream.opened).toEqual(['/a2ui/stream?since=7', '/a2ui/stream?since=7']);
    expect(stream.state.closed).toBeGreaterThanOrEqual(1);
  });

  it('ignores control frames it does not understand', async () => {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces' ? response({ latest_seq: 1, surfaces: [] }) : response({}),
    );
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
    stream.state.handlers!.onControl({ type: 'somethingElse' });
    await flush();
    expect(stream.opened).toHaveLength(1);
  });
});

describe('Transport — postAction', () => {
  beforeEach(() => {
    store.apply(null, createEnvelope('s1', 'secret-nonce'));
    store.connection = 'live';
  });

  it('posts the A2UI action envelope with the nonce and the data model', async () => {
    const { impl, calls } = fakeFetch(() => response({ ok: true, message: 'approved', resolved: true }));
    active = new Transport({ fetchImpl: impl });

    const result = await active.postAction('s1', 'approve', 'btn_yes', { choice: 'yes' });

    expect(result).toEqual({ ok: true, message: 'approved', resolved: true });
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/a2ui/action');
    expect(calls[0].init?.method).toBe('POST');
    // Content-Type is the actual CSRF control on this endpoint, not decoration.
    expect(calls[0].init?.headers).toEqual({ 'Content-Type': 'application/json' });

    const body = JSON.parse(String(calls[0].init?.body));
    expect(body.version).toBe('v1.0');
    expect(body.action.name).toBe('approve');
    expect(body.action.surfaceId).toBe('s1');
    expect(body.action.sourceComponentId).toBe('btn_yes');
    expect(body.action.context).toEqual({ choice: 'yes' });
    expect(body.action.metadata.extensions.com_nous_nonce).toBe('secret-nonce');
    expect(Number.isNaN(Date.parse(body.action.timestamp))).toBe(false);
    expect(body.a2uiRendererDataModel).toEqual({
      version: 'v1.0',
      surfaces: { s1: { formData: { choice: 'yes' } } },
    });
  });

  it('sends the CURRENT data model, including local two-way edits', async () => {
    store.surfaces.s1.dataModel.formData = { choice: 'no', note: 'edited locally' };
    const { impl, calls } = fakeFetch(() => response({ ok: true }));
    active = new Transport({ fetchImpl: impl });
    await active.postAction('s1', 'approve', 'btn', {});
    const body = JSON.parse(String(calls[0].init?.body));
    expect(body.a2uiRendererDataModel.surfaces.s1.formData).toEqual({
      choice: 'no',
      note: 'edited locally',
    });
  });

  it('resolves (never throws) on a non-2xx, surfacing the server message', async () => {
    const { impl } = fakeFetch(() => response({ error: { message: 'nonce mismatch' } }, 409));
    active = new Transport({ fetchImpl: impl });
    const result = await active.postAction('s1', 'approve', 'btn', {});
    expect(result).toEqual({ ok: false, message: 'nonce mismatch' });
  });

  it('falls back to the status code when the error body carries no message', async () => {
    const { impl } = fakeFetch(() => response({}, 500));
    active = new Transport({ fetchImpl: impl });
    const result = await active.postAction('s1', 'approve', 'btn', {});
    expect(result).toEqual({ ok: false, message: 'HTTP 500' });
  });

  it('resolves with the failure when the network throws', async () => {
    const impl = (() => Promise.reject(new Error('offline'))) as unknown as typeof fetch;
    active = new Transport({ fetchImpl: impl });
    const result = await active.postAction('s1', 'approve', 'btn', {});
    expect(result).toEqual({ ok: false, message: 'offline' });
  });

  it('still posts for an unknown surface, with an empty nonce and model', async () => {
    const { impl, calls } = fakeFetch(() => response({ ok: true }));
    active = new Transport({ fetchImpl: impl });
    await active.postAction('ghost', 'approve', 'btn', {});
    const body = JSON.parse(String(calls[0].init?.body));
    expect(body.action.metadata.extensions.com_nous_nonce).toBe('');
    expect(body.a2uiRendererDataModel.surfaces.ghost).toEqual({});
  });
});

describe('Transport — partial offline-warm index (F092 Phase 4)', () => {
  it('re-hydrates once from the live index after the stream OPENS on a partial one', async () => {
    // First index is the SW's degraded warm (partial, one surface). The
    // refresh must wait for the stream's OPEN event — construction is not
    // connection (codex round 6): offline, the EventSource exists but
    // never opens, and re-cycling then would just consume the same cached
    // partial index.
    const stream = fakeStream();
    let indexCalls = 0;
    const { impl } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces') {
        indexCalls += 1;
        if (indexCalls === 1) {
          return response({ latest_seq: 0, partial: true, surfaces: [{ surface_id: 'a' }] });
        }
        return response({
          latest_seq: 9,
          surfaces: [{ surface_id: 'a' }, { surface_id: 'b' }],
        });
      }
      if (url === '/a2ui/surfaces/a') return response(createEnvelope('a'));
      if (url === '/a2ui/surfaces/b') return response(createEnvelope('b'));
      throw new Error('unexpected url ' + url);
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
    await flush();

    // No open yet (still "connecting") — NO refresh may have happened.
    expect(indexCalls).toBe(1);

    stream.state.handlers!.onOpen();
    await flush();

    expect(indexCalls).toBe(2);
    expect(Object.keys(store.surfaces).sort()).toEqual(['a', 'b']);

    // The refreshed (full) stream opening again must not re-trigger.
    stream.state.handlers!.onOpen();
    await flush();
    expect(indexCalls).toBe(2);
    expect(store.connection).toBe('live');
  });

  it('does not loop when the refreshed index is partial again', async () => {
    const stream = fakeStream();
    let indexCalls = 0;
    const { impl } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces') {
        indexCalls += 1;
        return response({ latest_seq: 0, partial: true, surfaces: [{ surface_id: 'a' }] });
      }
      if (url === '/a2ui/surfaces/a') return response(createEnvelope('a'));
      throw new Error('unexpected url ' + url);
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
    await flush();
    stream.state.handlers!.onOpen();
    await flush();
    stream.state.handlers!.onOpen();
    await flush();

    expect(indexCalls).toBe(2);
  });
});

describe('Transport — callAgentFunction', () => {
  // Phase 2 RPC: the agentFunctionResponse envelope rides back in the HTTP
  // response, and the surface nonce travels in metadata.extensions exactly
  // like actions — the server's trust pipeline is shared.
  beforeEach(() => {
    store.apply(null, createEnvelope('s1', 'nonce-s1'));
    store.connection = 'live';
  });

  it('posts the callAgentFunction envelope with the surface nonce', async () => {
    const { impl, calls } = fakeFetch(() =>
      response({
        version: 'v1.0',
        agentFunctionResponse: { functionCallId: 'x', value: { nodes: [] } },
      }),
    );
    active = new Transport({ fetchImpl: impl });

    const result = await active.callAgentFunction('s1', 'expandGraphNode', { nodeId: 'n-1' });

    expect(result.ok).toBe(true);
    expect(result.value).toEqual({ nodes: [] });
    expect(calls[0].url).toBe('/a2ui/call');
    const body = JSON.parse(String(calls[0].init?.body));
    expect(body.callAgentFunction.surfaceId).toBe('s1');
    expect(body.callAgentFunction.functionCallId).toBeTruthy();
    expect(body.callAgentFunction.callFunction).toEqual({
      call: 'expandGraphNode',
      args: { nodeId: 'n-1' },
    });
    expect(body.metadata.extensions.com_nous_nonce).toBe('nonce-s1');
  });

  it('surfaces the error message from an agentFunctionResponse error', async () => {
    const { impl } = fakeFetch(() =>
      response(
        {
          version: 'v1.0',
          agentFunctionResponse: {
            functionCallId: 'x',
            error: { code: 'RATE_LIMITED', message: 'too many calls; slow down' },
          },
        },
        429,
      ),
    );
    active = new Transport({ fetchImpl: impl });

    const result = await active.callAgentFunction('s1', 'expandGraphNode', {});

    expect(result).toEqual({ ok: false, message: 'too many calls; slow down' });
  });

  it('falls back to the status code when the error body is bare', async () => {
    const { impl } = fakeFetch(() => response({}, 503));
    active = new Transport({ fetchImpl: impl });

    const result = await active.callAgentFunction('s1', 'expandGraphNode', {});

    expect(result).toEqual({ ok: false, message: 'HTTP 503' });
  });

  it('resolves with the failure when the network throws', async () => {
    const impl = (() => Promise.reject(new Error('offline'))) as unknown as typeof fetch;
    active = new Transport({ fetchImpl: impl });

    const result = await active.callAgentFunction('s1', 'expandGraphNode', {});

    expect(result).toEqual({ ok: false, message: 'offline' });
  });
});

describe('Transport — the server refuses the page (401/403, a login page)', () => {
  const refusal = { error: { code: 'OWNER_PROOF_REQUIRED', message: 'no' } };
  const html = (): FakeResponse => response({}, 200, { 'content-type': 'text/html; charset=utf-8' });
  const redirected = (): FakeResponse => ({ ...response({}), redirected: true }) as FakeResponse;

  it.each([
    ['a 403 from the index', 403, () => response(refusal, 403)],
    ['a 401 from the index', 401, () => response(refusal, 401)],
    ['a redirect to a login page', 200, redirected],
    ['HTML with status 200', 200, html],
  ])('says refused, not error, on %s, and drops the old cards', async (_n, _s, answer) => {
    store.apply(null, createEnvelope('old') as never);
    const stream = fakeStream();
    const { impl } = fakeFetch(() => answer());
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 60000 });
    await active.connect();
    expect(store.connection).toBe('refused');
    expect(store.surfaces.old).toBeUndefined();
    expect(stream.opened).toEqual([]);
  });

  it('says refused when a single card is refused', async () => {
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces'
        ? response({ latest_seq: 1, surfaces: [{ surface_id: 'a' }] })
        : response(refusal, 403),
    );
    active = new Transport({ streamFactory: fakeStream().factory, fetchImpl: impl, backoffMs: 60000 });
    await active.connect();
    expect(store.connection).toBe('refused');
  });

  it('keeps saying refused through the retries and clears when a try is answered', async () => {
    vi.useFakeTimers();
    const stream = fakeStream();
    let refused = true;
    const { impl, calls } = fakeFetch((url) =>
      refused
        ? response(refusal, 403)
        : url === '/a2ui/surfaces'
          ? response({ latest_seq: 0, surfaces: [] })
          : response({}),
    );
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 1000 });
    await active.connect();
    await vi.advanceTimersByTimeAsync(2000);
    expect(store.connection).toBe('refused');
    // one index read per try, no stream, and the wait grows
    expect(calls.map((c) => c.url)).toEqual(['/a2ui/surfaces', '/a2ui/surfaces']);
    refused = false;
    await vi.advanceTimersByTimeAsync(60000);
    expect(store.connection).toBe('resyncing');
    stream.state.handlers!.onOpen();
    expect(store.connection).toBe('live');
  });

  it('stays refused while the next try is on its way', async () => {
    vi.useFakeTimers();
    let answer: (r: FakeResponse) => void = () => {};
    let first = true;
    const { impl } = fakeFetch(() => {
      if (!first) return new Promise<FakeResponse>((resolve) => (answer = resolve)) as never;
      first = false;
      return response(refusal, 403);
    });
    active = new Transport({ streamFactory: fakeStream().factory, fetchImpl: impl, backoffMs: 1000 });
    await active.connect();
    await vi.advanceTimersByTimeAsync(2000);
    expect(store.connection).toBe('refused');
    answer(response(refusal, 403));
  });

  it('stays refused when a later try gets no answer at all', async () => {
    vi.useFakeTimers();
    let tries = 0;
    const { impl } = fakeFetch(() => {
      if (++tries > 1) throw new TypeError('no network');
      return response(refusal, 403);
    });
    active = new Transport({ streamFactory: fakeStream().factory, fetchImpl: impl, backoffMs: 1000 });
    await active.connect();
    await vi.advanceTimersByTimeAsync(2000);
    expect([tries, store.connection]).toEqual([2, 'refused']);
  });

  it.each([404, 500])('a card that leads to a login page is a refusal, also with a %i at its end', async (status) => {
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces'
        ? response({ latest_seq: 1, surfaces: [{ surface_id: 'a' }] })
        : ({ ...response({}, status), redirected: true } as FakeResponse),
    );
    active = new Transport({ streamFactory: fakeStream().factory, fetchImpl: impl, backoffMs: 60000 });
    await active.connect();
    expect([store.connection, store.skipped]).toEqual(['refused', 0]);
  });

  it('a redirect to another address is a refusal', async () => {
    const { impl } = fakeFetch(() => ({ ...response({}, 0), type: 'opaqueredirect' }) as FakeResponse);
    active = new Transport({ streamFactory: fakeStream().factory, fetchImpl: impl, backoffMs: 60000 });
    await active.connect();
    expect(store.connection).toBe('refused');
  });

  it('a plain 500 is still an error, not a refusal', async () => {
    const { impl } = fakeFetch(() => response({}, 500));
    active = new Transport({ streamFactory: fakeStream().factory, fetchImpl: impl, backoffMs: 60000 });
    await active.connect();
    expect(store.connection).toBe('error');
  });
});

describe('Transport — what a person typed survives a reload of the cards', () => {
  // A broken stream loads every card again and replaces the page's copy. The
  // card is the same card while its nonce is the same.
  async function reload(model: unknown, nonce: string) {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) =>
      url === '/a2ui/surfaces'
        ? response({ latest_seq: 1, surfaces: [{ surface_id: 's1' }] })
        : response({ ...createEnvelope('s1', nonce), createSurface: { ...createEnvelope('s1', nonce).createSurface, dataModel: model } }),
    );
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl });
    await active.connect();
  }

  beforeEach(() => {
    store.apply(null, createEnvelope('s1', 'n1'));
    store.edit('s1', '/formData/answer', 'half a sentence');
    store.edit('s1', '/formData/choice', 'no');
  });

  it('puts the typed text back when the same card is loaded again', async () => {
    await reload({ formData: { choice: 'yes' } }, 'n1');
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'no', answer: 'half a sentence' });
  });

  it('puts it back after a server resync, which empties the page first', async () => {
    store.resync();
    await reload({ formData: { choice: 'yes' } }, 'n1');
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'no', answer: 'half a sentence' });
  });

  it('starts a replaced card (new nonce) empty', async () => {
    await reload({ formData: { choice: 'yes' } }, 'n2');
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'yes' });
  });

  it('keeps what the server changed meanwhile and restores the rest', async () => {
    await reload({ formData: { choice: 'maybe' } }, 'n1');
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'maybe', answer: 'half a sentence' });
  });

  it('goes on from the server value when that one won, by a load or by a change on the stream', async () => {
    const loaded = () => reload({ formData: { choice: 'maybe', answer: 'from the server' } }, 'n1');
    await loaded();
    store.edit('s1', '/formData/choice', 'typed after it');
    await loaded();
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'typed after it', answer: 'from the server' });
    store.apply(null, { updateDataModel: { surfaceId: 's1', path: '/formData', value: { choice: 'maybe', answer: 'from the server' } } });
    store.edit('s1', '/formData/answer', 'typed after that');
    await loaded();
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'maybe', answer: 'typed after that' });
  });

  it('does not bring back text that was sent', async () => {
    const { impl } = fakeFetch(() => response({ ok: true }));
    store.connection = 'live';
    await new Transport({ fetchImpl: impl }).postAction('s1', 'send', 'btn', {});
    await reload({ formData: { choice: 'yes' } }, 'n1');
    expect(store.surfaces.s1.dataModel.formData).toEqual({ choice: 'yes' });
  });
});

describe('Transport — a card that cannot be loaded does not stop the start', () => {
  function start(bad: number | 'network') {
    const stream = fakeStream();
    const { impl } = fakeFetch((url) => {
      if (url === '/a2ui/surfaces')
        return response({ latest_seq: 3, surfaces: [{ surface_id: 'a' }, { surface_id: 'bad' }, { surface_id: 'c' }] });
      if (url === '/a2ui/surfaces/bad') {
        if (bad === 'network') throw new Error('offline');
        return response({}, bad);
      }
      return response(createEnvelope(url.slice(-1)));
    });
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 60000 });
    return { stream, connected: active.connect() };
  }

  it('skips a gone card (404) without a word and opens the stream', async () => {
    const { stream, connected } = start(404);
    await connected;
    expect(Object.keys(store.surfaces).sort()).toEqual(['a', 'c']);
    expect(stream.opened).toEqual(['/a2ui/stream?since=3']);
    expect(store.skipped).toBe(0);
    expect(store.connection).not.toBe('error');
  });

  it('skips any other bad answer, counts it and opens the stream', async () => {
    const { stream, connected } = start(500);
    await connected;
    expect(Object.keys(store.surfaces).sort()).toEqual(['a', 'c']);
    expect(stream.opened).toEqual(['/a2ui/stream?since=3']);
    expect(store.skipped).toBe(1);
  });

  describe('and is asked for again', () => {
    afterEach(() => void vi.useRealTimers());

    /** A bad card whose answers come from `next`, one by one; the last one stays. */
    async function again(...next: (() => FakeResponse)[]) {
      vi.useFakeTimers();
      const stream = fakeStream();
      const { impl, calls } = fakeFetch((url) => {
        if (url === '/a2ui/surfaces') return response({ latest_seq: 3, surfaces: [{ surface_id: 'a' }, { surface_id: 'bad' }] });
        if (url === '/a2ui/surfaces/a') return response(createEnvelope('a'));
        return (next.length > 1 ? next.shift()! : next[0])();
      });
      active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 1000 });
      await active.connect();
      stream.state.handlers!.onOpen();
      const asked = (id: string) => calls.filter((c) => c.url === `/a2ui/surfaces/${id}`).length;
      return { stream, asked };
    }
    const broken = () => response({}, 500);

    it('alone, with growing pauses, until it is there', async () => {
      const { stream, asked } = await again(broken, broken, () => response(createEnvelope('bad'), 200, { 'x-a2ui-upto-seq': '9' }));
      expect(store.skipped).toBe(1);
      await vi.advanceTimersByTimeAsync(2000);
      expect([asked('bad'), store.skipped]).toEqual([2, 1]);
      await vi.advanceTimersByTimeAsync(3999);
      expect(asked('bad')).toBe(2);
      await vi.advanceTimersByTimeAsync(1);
      expect([store.surfaces.bad !== undefined, store.skipped, store.connection]).toEqual([true, 0, 'live']);
      stream.state.handlers!.onA2ui(8, { deleteSurface: { surfaceId: 'bad' } });
      expect(store.surfaces.bad).toBeDefined(); // its own watermark counts
      await vi.advanceTimersByTimeAsync(300_000);
      expect([asked('bad'), asked('a'), stream.opened.length]).toEqual([3, 1, 1]);
    });

    it('and its old version is gone until then, but not what was typed on it', async () => {
      const card = () => response(createEnvelope('bad'));
      const { stream } = await again(card, broken, card);
      store.edit('bad', '/formData/choice', 'half a sentence');
      stream.state.handlers!.onError();
      await vi.advanceTimersByTimeAsync(2000);
      expect([Object.keys(store.surfaces), store.skipped]).toEqual([['a'], 1]);
      stream.state.handlers!.onOpen();
      await vi.advanceTimersByTimeAsync(2000);
      expect([store.surfaces.bad?.dataModel.formData, store.skipped]).toEqual([{ choice: 'half a sentence' }, 0]);
    });

    it('until it is gone', async () => {
      const { asked } = await again(broken, () => response({}, 404));
      await vi.advanceTimersByTimeAsync(300_000);
      expect([asked('bad'), store.skipped]).toEqual([2, 0]);
    });

    it('until the page is refused', async () => {
      const { asked } = await again(broken, () => response({}, 403));
      await vi.advanceTimersByTimeAsync(2000);
      expect(store.connection).toBe('refused');
      const n = asked('bad');
      active!.stop();
      await vi.advanceTimersByTimeAsync(300_000);
      expect(asked('bad')).toBe(n);
    });

    it('once more when a change came on the stream while its copy was on the way', async () => {
      const { stream, asked } = await again(
        broken,
        () => (stream.state.handlers!.onA2ui(4, { updateDataModel: { surfaceId: 'bad', path: '/x', value: 'new' } }), response(createEnvelope('bad'))),
        () => response(createEnvelope('bad', 'n2')),
      );
      await vi.advanceTimersByTimeAsync(2000);
      expect(store.surfaces.bad).toBeUndefined();
      await vi.advanceTimersByTimeAsync(4000);
      expect([store.surfaces.bad.nonce, asked('bad')]).toEqual(['n2', 3]);
    });

    it('also when that change came late, with a number below the highest', async () => {
      const change = (seq: number) => stream.state.handlers!.onA2ui(seq, { updateDataModel: { surfaceId: 'bad', path: '/x', value: seq } });
      const { stream, asked } = await again(broken, () => (change(4), response(createEnvelope('bad'))), () => response(createEnvelope('bad', 'n2')));
      change(5);
      await vi.advanceTimersByTimeAsync(2000);
      expect(store.surfaces.bad).toBeUndefined();
      await vi.advanceTimersByTimeAsync(4000);
      expect([store.surfaces.bad.nonce, asked('bad')]).toEqual(['n2', 3]);
    });

    it('and a login that runs out meanwhile leaves one chain of retries, not two', async () => {
      vi.useFakeTimers();
      const stream = fakeStream();
      let refused = false;
      const { impl, calls } = fakeFetch((url) => {
        if (refused) return response({}, 403);
        return url === '/a2ui/surfaces' ? response({ latest_seq: 3, surfaces: [{ surface_id: 'bad' }] }) : broken();
      });
      active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 1000 });
      await active.connect();
      refused = true;
      stream.state.handlers!.onError(); // it asks again for the page, and the card's own try is refused
      await vi.advanceTimersByTimeAsync(100_000);
      const before = calls.length;
      await vi.advanceTimersByTimeAsync(160_000); // the longest pause is 16 s here
      expect(calls.length - before).toBe(10);
    });

    it('not after a new round has begun', async () => {
      const { stream, asked } = await again(broken, () => response(createEnvelope('bad')));
      stream.state.handlers!.onControl({ type: 'resync' });
      await vi.advanceTimersByTimeAsync(300_000);
      expect(asked('bad')).toBe(2);
    });
  });

  it('a round that a later one overtook opens no stream of its own', async () => {
    const stream = fakeStream();
    const answers: (() => void)[] = [];
    const impl = ((url: string) => {
      if (url === '/a2ui/surfaces') return Promise.resolve(response({ latest_seq: 3, surfaces: [{ surface_id: 'a' }] }));
      return new Promise((resolve) => answers.push(() => resolve(response(createEnvelope('a')))));
    }) as unknown as typeof fetch;
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 60000 });
    void active.connect();
    await flush(); // the first waits for its card
    void active.connect();
    await flush();
    answers.forEach((answer) => answer());
    await flush();
    expect([answers.length, stream.opened.length]).toEqual([2, 1]);
  });

  it('a round that begins early takes the place of the one that was to come', async () => {
    vi.useFakeTimers();
    const stream = fakeStream();
    const { impl } = fakeFetch(() => response({ latest_seq: 3, surfaces: [] }));
    active = new Transport({ streamFactory: stream.factory, fetchImpl: impl, backoffMs: 1000 });
    await active.connect();
    stream.state.handlers!.onError();
    await active.connect();
    stream.state.handlers!.onOpen();
    await vi.advanceTimersByTimeAsync(300_000);
    expect(stream.opened.length).toBe(2);
    vi.useRealTimers();
  });

  it('still repeats the whole round on a network error', async () => {
    const { stream, connected } = start('network');
    await connected;
    expect(stream.opened).toEqual([]);
    expect(store.connection).toBe('error');
  });
});
