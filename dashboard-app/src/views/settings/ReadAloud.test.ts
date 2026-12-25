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
  expect(screen.getAllByRole('button', { name: /^Try / })).toHaveLength(3);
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

it('browses models without saving, estimates the chosen cost, and previews a custom name', async () => {
  const state = { provider: 'deepgram', voice: 'aura-2-orion-en', daily_limit: 20000, used_today: 10,
    usable: true, can_store_key: true, key_stored: true, voices: [
      { id: 'aura-2-orion-en', model: 'aura-2', name: 'Orion' },
      { id: 'flux-sienna-en', model: 'flux', name: 'Sienna' },
    ] };
  const patches: object[] = [];
  const samples: object[] = [];
  vi.stubGlobal('Audio', vi.fn(function () {
    return { play: async () => {}, pause() {}, removeAttribute() {}, load() {} };
  }));
  vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
    if (init.method === 'PATCH') {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patch.voice === 'flux-other-en') state.voices.push({ id: patch.voice, model: 'flux', name: 'Other' });
      Object.assign(state, patch);
    }
    if (init.method === 'POST') {
      samples.push(JSON.parse(String(init.body)));
      return Response.json({ error: { code: 'VOICE_UNKNOWN', message: 'Deepgram does not recognize this voice.' } }, { status: 400 });
    }
    return Response.json(state);
  });
  render(ReadAloud);
  expect(await screen.findByText(/At most about \$0.60 a day with Aura-2/)).toBeTruthy();
  await fireEvent.click(screen.getByLabelText('Flux'));
  expect(screen.getByText(/Still using Orion/)).toBeTruthy();
  expect(patches).toEqual([]);
  expect(screen.queryByLabelText('Orion')).toBeNull();
  await fireEvent.click(screen.getByLabelText('Sienna'));
  expect(await screen.findByText(/At most about \$0.90 a day with Flux/)).toBeTruthy();
  const input = screen.getByLabelText('Another voice');
  const sample = screen.getByRole('button', { name: 'Try another voice' }) as HTMLButtonElement;
  await fireEvent.input(input, { target: { value: 'flux-wrong-fr' } });
  expect(sample.disabled).toBe(true);
  await fireEvent.input(input, { target: { value: 'flux-missing-en' } });
  await fireEvent.click(sample);
  expect(await screen.findByText('Deepgram does not recognize this voice.')).toBeTruthy();
  expect(samples).toEqual([{ preview: true, voice: 'flux-missing-en' }]);
  await fireEvent.input(input, { target: { value: 'flux-other-en' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Use voice' }));
  expect((await screen.findByLabelText('Other') as HTMLInputElement).checked).toBe(true);
  expect(patches).toEqual([{ voice: 'flux-sienna-en' }, { voice: 'flux-other-en' }]);
});
