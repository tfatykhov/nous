import { describe, it, expect, beforeEach } from 'vitest';
import { SurfaceStore } from './store.svelte';

function createSurface(surfaceId = 's1', extras: Record<string, unknown> = {}) {
  return {
    version: 'v1.0',
    createSurface: {
      surfaceId,
      catalogId: 'https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json',
      components: [
        { id: 'root', component: 'Card', child: 'body' },
        { id: 'body', component: 'Text', text: 'hello' },
      ],
      dataModel: { formData: { email: '' } },
      ...extras,
    },
  };
}

describe('SurfaceStore — envelope application', () => {
  let store: SurfaceStore;
  beforeEach(() => {
    store = new SurfaceStore();
  });

  it('createSurface indexes components by id and seeds the data model', () => {
    store.apply(1, createSurface());
    const s = store.surfaces.s1;
    expect(Object.keys(s.components)).toEqual(['root', 'body']);
    expect(s.components.root.component).toBe('Card');
    expect(s.dataModel).toEqual({ formData: { email: '' } });
    expect(s.catalogId).toContain('basic/catalog.json');
  });

  it('createSurface tolerates absent components/dataModel (fixture 32 shape)', () => {
    store.apply(1, {
      version: 'v1.0',
      createSurface: { surfaceId: 'bare', catalogId: 'c', sendDataModel: true },
    } as never);
    expect(store.surfaces.bare.components).toEqual({});
    expect(store.surfaces.bare.dataModel).toEqual({});
  });

  it('extracts nonce and priority from metadata.extensions', () => {
    store.apply(
      1,
      createSurface('s1', {
        metadata: { extensions: { com_nous_nonce: 'abc123', com_nous_priority: 2 } },
      }),
    );
    expect(store.surfaces.s1.nonce).toBe('abc123');
    expect(store.surfaces.s1.priority).toBe(2);
  });

  it('defaults nonce to "" and priority to 0 when extensions are absent', () => {
    store.apply(1, createSurface());
    expect(store.surfaces.s1.nonce).toBe('');
    expect(store.surfaces.s1.priority).toBe(0);
  });

  it('updateComponents upserts by id, leaving untouched components alone', () => {
    store.apply(1, createSurface());
    store.apply(2, {
      updateComponents: {
        surfaceId: 's1',
        components: [
          { id: 'body', component: 'Text', text: 'changed' },
          { id: 'extra', component: 'Divider' },
        ],
      },
    });
    expect(store.surfaces.s1.components.body.text).toBe('changed');
    expect(store.surfaces.s1.components.extra.component).toBe('Divider');
    expect(store.surfaces.s1.components.root.component).toBe('Card');
  });

  it('ignores updates addressed to an unknown surface', () => {
    store.apply(1, { updateComponents: { surfaceId: 'ghost', components: [] } });
    store.apply(2, { updateDataModel: { surfaceId: 'ghost', path: '/a', value: 1 } });
    expect(store.surfaces.ghost).toBeUndefined();
  });

  it('updateDataModel with a path patches in place', () => {
    store.apply(1, createSurface());
    store.apply(2, { updateDataModel: { surfaceId: 's1', path: '/formData/email', value: 'a@b.co' } });
    expect(store.surfaces.s1.dataModel).toEqual({ formData: { email: 'a@b.co' } });
  });

  it('updateDataModel with a null value deletes the key', () => {
    store.apply(1, createSurface());
    store.apply(2, { updateDataModel: { surfaceId: 's1', path: '/formData/email', value: null } });
    expect(store.surfaces.s1.dataModel).toEqual({ formData: {} });
  });

  it('updateDataModel replaces the whole model when path is OMITTED (fixture 32)', () => {
    store.apply(1, createSurface());
    store.apply(2, { updateDataModel: { surfaceId: 's1', value: { now: '2025-12-15' } } });
    expect(store.surfaces.s1.dataModel).toEqual({ now: '2025-12-15' });
  });

  it('updateDataModel replaces the whole model when path is "/"', () => {
    store.apply(1, createSurface());
    store.apply(2, { updateDataModel: { surfaceId: 's1', path: '/', value: { fresh: true } } });
    expect(store.surfaces.s1.dataModel).toEqual({ fresh: true });
  });

  it('deleteSurface removes the surface', () => {
    store.apply(1, createSurface());
    store.apply(2, { deleteSurface: { surfaceId: 's1' } });
    expect(store.surfaces.s1).toBeUndefined();
  });
});

describe('SurfaceStore — seq dedupe', () => {
  let store: SurfaceStore;
  beforeEach(() => {
    store = new SurfaceStore();
  });

  it('applies the same seq twice only once (replay/live-tail overlap)', () => {
    store.apply(1, createSurface());
    const patch = { updateDataModel: { surfaceId: 's1', path: '/count', value: 5 } };
    store.apply(2, patch);
    // A redelivery of seq 2 must be a no-op even though the envelope differs.
    store.apply(2, { updateDataModel: { surfaceId: 's1', path: '/count', value: 99 } });
    expect(store.surfaces.s1.dataModel.count).toBe(5);
    expect(store.lastSeq).toBe(2);
  });

  it('applies unseen lower seqs (out-of-order commits) exactly once', () => {
    // Two overlapping server transactions can commit seq 12 before seq 11,
    // so an unseen LOWER seq is legitimate and must apply (codex P1: a
    // monotonic watermark dropped it forever). Only true redeliveries drop.
    store.apply(5, createSurface());
    store.apply(3, { updateDataModel: { surfaceId: 's1', path: '/count', value: 1 } });
    expect(store.surfaces.s1.dataModel.count).toBe(1);
    store.apply(3, { updateDataModel: { surfaceId: 's1', path: '/count', value: 99 } });
    expect(store.surfaces.s1.dataModel.count).toBe(1);
    expect(store.lastSeq).toBe(5);
  });

  it('seq=null always applies and never moves the watermark (snapshot hydration)', () => {
    store.apply(7, createSurface());
    store.apply(null, createSurface('s2'));
    expect(store.surfaces.s2).toBeDefined();
    expect(store.lastSeq).toBe(7);
  });
});

describe('SurfaceStore — pruneAbsent / reset / ordered', () => {
  let store: SurfaceStore;
  beforeEach(() => {
    store = new SurfaceStore();
  });

  it('pruneAbsent drops local surfaces the live index no longer lists', () => {
    store.apply(null, createSurface('keep'));
    store.apply(null, createSurface('zombie'));
    store.pruneAbsent(new Set(['keep']));
    expect(store.surfaces.keep).toBeDefined();
    expect(store.surfaces.zombie).toBeUndefined();
  });

  it('pruneAbsent with an empty index clears everything', () => {
    store.apply(null, createSurface('a'));
    store.pruneAbsent(new Set());
    expect(Object.keys(store.surfaces)).toEqual([]);
  });

  it('reset clears surfaces and the seq watermark', () => {
    store.apply(9, createSurface());
    store.reset();
    expect(Object.keys(store.surfaces)).toEqual([]);
    expect(store.lastSeq).toBe(0);
  });

  it('ordered() sorts by priority descending', () => {
    store.apply(null, createSurface('low', { metadata: { extensions: { com_nous_priority: 0 } } }));
    store.apply(null, createSurface('high', { metadata: { extensions: { com_nous_priority: 2 } } }));
    store.apply(null, createSurface('mid', { metadata: { extensions: { com_nous_priority: 1 } } }));
    expect(store.ordered().map((s) => s.surfaceId)).toEqual(['high', 'mid', 'low']);
  });
});

describe('SurfaceStore — what was typed outlives a reload of the page', () => {
  const card = (nonce: string, model = {}) =>
    createSurface('s1', { dataModel: { ...model }, metadata: { extensions: { com_nous_nonce: nonce } } });
  const typedIn = () => {
    const store = new SurfaceStore();
    store.apply(null, card('n1'));
    store.edit('s1', '/answer', 'half a sentence');
    return store;
  };
  /** The page is loaded again and gets the card with this nonce. */
  const model = (nonce = 'n1') => {
    const store = new SurfaceStore();
    store.pruneAbsent(new Set(['s1']));
    store.apply(null, card(nonce));
    return store.surfaces.s1.dataModel;
  };
  beforeEach(() => sessionStorage.clear());

  it('comes back on the same card, not on a replaced one, and not after that', () => {
    typedIn();
    expect(model()).toEqual({ answer: 'half a sentence' });
    expect(model('n2')).toEqual({});
    expect(model()).toEqual({});
  });

  it('is there when a new login made the page let the cards go', () => {
    typedIn().resync();
    expect(model()).toEqual({ answer: 'half a sentence' });
  });

  it('never holds what an obscured field had', () => {
    const store = typedIn();
    store.edit('s1', '/pin', 'hush 1');
    store.edit('s1', '/pin', 'hush 2', true);
    store.edit('s1', '/pin', 'hush 3'); // the same place by a plain field: it stays secret
    expect(JSON.stringify({ ...sessionStorage })).not.toContain('hush');
    expect(model()).toEqual({ answer: 'half a sentence' });
    store.apply(null, card('n1')); // the card alone is loaded again: the page still knows it
    expect(store.surfaces.s1.dataModel.pin).toBe('hush 3');
  });

  it.each<[string, (s: SurfaceStore) => void]>([
    ['sent', (s) => s.clearTyped('s1')],
    ['closed', (s) => s.apply(null, { deleteSurface: { surfaceId: 's1' } })],
    ['no longer listed', () => new SurfaceStore().pruneAbsent(new Set())],
  ])('is gone when the card was %s', (_, end) => {
    end(typedIn());
    expect(sessionStorage).toHaveLength(0);
  });

  it('stays when the list came from a part of the offline copy', () => {
    typedIn();
    new SurfaceStore().pruneAbsent(new Set(), true);
    expect(model()).toEqual({ answer: 'half a sentence' });
  });
});

describe('SurfaceStore — per-surface snapshot watermarks', () => {
  it('setSurfaceUpto suppresses covered envelopes without moving the stream cursor', () => {
    // codex P1: raising lastSeq from a per-surface upto opened the stream
    // PAST envelopes for surfaces the index missed. The upto only
    // suppresses re-application; the cursor stays at the index watermark.
    const store = new SurfaceStore();
    store.apply(null, createSurface('snap'));
    store.setSurfaceUpto('snap', 12);
    expect(store.lastSeq).toBe(0);

    // A covered envelope (seq 12 <= upto) must NOT clobber hydrated state…
    store.apply(12, { updateDataModel: { surfaceId: 'snap', path: '/x', value: 'stale' } });
    expect(store.surfaces.snap.dataModel.x).toBeUndefined();

    // …but an uncovered one for ANOTHER surface applies normally.
    store.apply(11, createSurface('missed'));
    expect(store.surfaces.missed).toBeDefined();
  });
});
