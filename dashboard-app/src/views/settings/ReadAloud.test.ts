import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ReadAloud from './ReadAloud.svelte';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('saves a choice, write-only key and limit, then removes the key', async () => {
  const patches: object[] = [];
  const state = { provider: 'device', voice: 'first', daily_limit: 10000, used_today: 10, usable: false,
    can_store_key: true, key_stored: false, voices: [{ id: 'first', name: 'First' }, { id: 'other', name: 'Other' }] };
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (init.method === 'PATCH') {
      expect(url).toBe('/settings/read-aloud');
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if ('key' in patch) state.key_stored = state.usable = !!patch.key;
      else Object.assign(state, patch);
    }
    return Response.json(state);
  });
  render(ReadAloud);
  await fireEvent.click(await screen.findByLabelText('Deepgram'));
  expect(await screen.findByText(/Nous sends the reply text to Deepgram/)).toBeTruthy();
  const field = await screen.findByLabelText('Deepgram key') as HTMLInputElement;
  await fireEvent.input(field, { target: { value: 'example-input' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save key' }));
  expect(await screen.findByText('Key stored')).toBeTruthy();
  expect(field.value).toBe('');
  expect(screen.getAllByRole('button', {name: /^Try /})).toHaveLength(2);
  await fireEvent.click(screen.getByLabelText('Other'));
  await waitFor(() => expect(state.voice).toBe('other'));
  await fireEvent.input(screen.getByLabelText('Daily character limit'), { target: { value: '500' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save limit' }));
  expect(await screen.findByText(/10 of 500 characters/)).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Remove key' }));
  await waitFor(() => expect(screen.queryByText('Key stored')).toBeNull());
  expect(patches).toEqual([{ provider: 'deepgram' }, { key: 'example-input' }, { voice: 'other' },
    { daily_limit: 500 }, { key: null }]);
});
