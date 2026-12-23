import { describe, it, expect, afterEach } from 'vitest';
import { render, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import Renderer from '../Renderer.svelte';
import { store } from '../store.svelte';

// A person writes in a card, the connection breaks, every card is loaded
// again and replaces the page's copy: the box must not come back empty.

const card = (nonce: string) => ({
  version: 'v1.0',
  createSurface: {
    surfaceId: 'tf',
    catalogId: 'nous-core',
    metadata: { extensions: { com_nous_nonce: nonce } },
    components: [
      { id: 'root', component: 'Column', children: ['f'] },
      { id: 'f', component: 'TextField', label: 'Answer', value: { path: '/answer' } },
    ],
    dataModel: { answer: '' },
  },
});

afterEach(() => {
  cleanup();
  store.reset();
});

describe('TextField — typed text across a reload of the card', () => {
  async function typeThenReload(nonce: string) {
    store.apply(null, card('n1'));
    const { container } = render(Renderer, { props: { surfaceId: 'tf', componentId: 'root' } });
    const box = () => container.querySelector('input') as HTMLInputElement;
    await fireEvent.input(box(), { target: { value: 'half a sentence' } });
    store.apply(null, card(nonce));
    await tick();
    return box().value;
  }

  it('keeps the text when the same card is loaded again', async () => {
    expect(await typeThenReload('n1')).toBe('half a sentence');
  });

  it('keeps the text of an obscured field out of the storage', async () => {
    const secret = card('n1');
    Object.assign(secret.createSurface.components[1], { variant: 'obscured' });
    store.apply(null, secret);
    const { container } = render(Renderer, { props: { surfaceId: 'tf', componentId: 'root' } });
    await fireEvent.input(container.querySelector('input')!, { target: { value: 'hush' } });
    expect(store.surfaces.tf.dataModel.answer).toBe('hush');
    expect(JSON.stringify({ ...sessionStorage })).not.toContain('hush');
  });

  it('starts empty when the card was replaced', async () => {
    expect(await typeThenReload('n2')).toBe('');
  });
});
