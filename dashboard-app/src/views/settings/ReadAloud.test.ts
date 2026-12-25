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
  const saveLimit = screen.getByRole('button', { name: 'Save limit' }) as HTMLButtonElement;
  await waitFor(() => expect(saveLimit.disabled).toBe(false));
  await fireEvent.click(saveLimit);
  expect(await screen.findByText(/10 of 500 characters/)).toBeTruthy();
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
  vi.stubGlobal('confirm', confirm);
  const remove = screen.getByRole('button', { name: 'Remove key' });
  await fireEvent.click(remove);
  expect(confirm).toHaveBeenCalledOnce();
  expect(patches).toHaveLength(4);
  expect(screen.getByText('Key stored')).toBeTruthy();
  await fireEvent.click(remove);
  await waitFor(() => expect(screen.queryByText('Key stored')).toBeNull());
  expect(patches).toEqual([{ provider: 'deepgram' }, { key: 'example-input' }, { voice: 'other' },
    { daily_limit: 500 }, { key: null }]);
});

it('keeps the saved provider and voice on a failed save', async () => {
  const state = { provider: 'deepgram', voice: 'first', daily_limit: 10000, used_today: 10, usable: true,
    can_store_key: true, key_stored: true, voices: [{ id: 'first', name: 'First' }, { id: 'other', name: 'Other' }] };
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    if (init.method === 'PATCH') throw new Error();
    return Response.json(state);
  });
  render(ReadAloud);
  await fireEvent.click(await screen.findByLabelText('Other'));
  await screen.findByRole('alert');
  expect((screen.getByLabelText('First') as HTMLInputElement).checked).toBe(true);
  expect((screen.getByLabelText('Other') as HTMLInputElement).checked).toBe(false);
  await fireEvent.click(screen.getByLabelText('Device voice'));
  await screen.findByRole('alert');
  expect((screen.getByLabelText('Deepgram') as HTMLInputElement).checked).toBe(true);
  expect((screen.getByLabelText('Device voice') as HTMLInputElement).checked).toBe(false);
});
