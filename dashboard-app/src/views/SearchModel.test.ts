import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import SearchModel from './SearchModel.svelte';

const server = { name: 'home', address: 'http://192.168.1.4:8000/v1', enabled: true, free: true };
const spec = {
  server: server.name, address: server.address, model: 'short', query_prefix: '', document_prefix: '',
  limit: 512, width: 384, shorten: false
};
const initial = {
  generation: 0, active: null, pending: null, previous: false, since: null, total: 30, built: 0,
  error: null, textOnly: true, watching: false, labels: { decision: 'Decision duplicates' },
  limits: { decision: .85 }, environment: false,
};
const props = { servers: [server], initial, revision: 2, legacy: '' };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('tests with invented text before consent and invalidates consent when the choice changes', async () => {
  const fetcher = vi.fn().mockImplementation(async () => Response.json({ spec, total: 30, over: 6 }));
  vi.stubGlobal('fetch', fetcher);
  render(SearchModel, { props });
  expect(screen.getByText(/Text search only/)).toBeTruthy();
  await fireEvent.click(screen.getByText('Choose an embedding model'));
  await fireEvent.input(screen.getByLabelText('Embedding model'), { target: { value: 'short' } });
  await fireEvent.click(screen.getByText('Test and count texts'));
  expect(await screen.findByText(/6 of 30 texts/)).toBeTruthy();
  expect(screen.getByText(/including private memories/).textContent).toContain(server.address);
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(JSON.parse(fetcher.mock.calls[0][1].body).action).toBe('preview');
  await fireEvent.input(screen.getByLabelText('Embedding model'), { target: { value: 'long' } });
  expect(screen.queryByText('Send texts and rebuild')).toBeNull();
});

it('keeps the date and paused jobs visible and confirms manual cutoffs only for the active generation', async () => {
  const status = { ...initial, generation: 1, active: spec, textOnly: false, since: '2026-12-20T12:00:00Z', watching: true };
  const fetcher = vi.fn().mockImplementation(async () => Response.json({ ...status, watching: false }));
  vi.stubGlobal('fetch', fetcher);
  render(SearchModel, { props: { ...props, initial: status } });
  expect(screen.getByText(/Thresholds unchecked since/).textContent).toContain('automatic merges');
  await fireEvent.click(screen.getByText('Review search thresholds'));
  await fireEvent.input(screen.getByLabelText('Decision duplicates'), { target: { value: '0.97' } });
  await fireEvent.click(screen.getByText('Confirm thresholds'));
  await waitFor(() => expect(screen.queryByText(/Thresholds unchecked/)).toBeNull());
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toMatchObject({
    action: 'confirm', generation: 1, limits: { decision: .97 },
  });
});

it('stops only the displayed attempt even while its server is unavailable', async () => {
  const status = { ...initial, pending: spec, attempt: 'first', error: 'Rebuild paused.' };
  const fetcher = vi.fn().mockImplementation(async () => Response.json(initial));
  vi.stubGlobal('fetch', fetcher);
  render(SearchModel, { props: { ...props, initial: status } });
  await fireEvent.click(screen.getByText('Stop the change'));
  expect(await screen.findByText(/Change stopped/)).toBeTruthy();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toMatchObject({ action: 'stop', attempt: 'first' });
  expect(screen.queryByText('Stop the change')).toBeNull();
});

it('shows the destination and resend count before returning to a previous model', async () => {
  const status = { ...initial, previous: true, generation: 2, back: spec, resend: 4 };
  const fetcher = vi.fn().mockImplementation(async () => Response.json({ ...status, pending: spec }));
  vi.stubGlobal('fetch', fetcher);
  render(SearchModel, { props: { ...props, initial: status } });
  expect(screen.getByText(/4 texts would go to/).textContent).toContain(server.address);
  expect(fetcher).not.toHaveBeenCalled();
  await fireEvent.click(screen.getByText('Go back to home / short'));
  expect(await screen.findByText('Stop the change')).toBeTruthy();
  expect(JSON.parse(fetcher.mock.calls[0][1].body)).toMatchObject({ action: 'back', generation: 2 });
});
