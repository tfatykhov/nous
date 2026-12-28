import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import Keys from './Keys.svelte';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const button = (name: string) => screen.getByRole('button', { name });
const fill = (name: string, value: string) =>
  fireEvent.input(screen.getByLabelText(name), { target: { value } });

it('explains why saving needs the host key file', async () => {
  vi.stubGlobal('fetch', async () => Response.json({ available: false, keys: [] }));
  render(Keys);
  await screen.findByText(/NOUS_MCP_CLIENT_KEY_FILE/);
  expect(button('Add key')).toHaveProperty('disabled', true);
});

it('adds a chat-only key, edits access without reading the saved value and confirms deletion', async () => {
  const calls: [string, string, Record<string, unknown>][] = [];
  let keys: object[] = [];
  vi.stubGlobal('fetch', async (url: string, opts: RequestInit) => {
    const method = opts.method ?? 'GET';
    const body = JSON.parse(String(opts.body || '{}'));
    calls.push([method, url, body]);
    if (method === 'DELETE') keys = [];
    else if (method !== 'GET') keys = [{
      name: 'LOOKUP', purpose: body.purpose, unattended: body.unattended, added: '2026-01-01T00:00:00Z', last_used: null,
    }];
    return Response.json({ available: true, keys });
  });
  render(Keys);
  await screen.findByText(/No keys saved/);
  await fireEvent.click(button('Add key'));
  await waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText('Name')));
  await fill('Name', 'LOOKUP');
  await fill('What is it for?', 'Example lookup');
  await fill('Value', 'synthetic input');
  expect(screen.getByLabelText('May be used without me')).toHaveProperty('checked', false);
  await fireEvent.click(button('Save key'));
  await screen.findByText('Chat only');
  expect(calls[1]).toEqual(['POST', '/integrations/keys/LOOKUP',
    { purpose: 'Example lookup', unattended: false, value: 'synthetic input' }]);
  expect(document.body.innerHTML).not.toContain('synthetic input');
  await fireEvent.click(button('Edit or replace'));
  expect(screen.getByLabelText('Replacement value')).toHaveProperty('value', '');
  await fireEvent.click(screen.getByLabelText('May be used without me'));
  await fireEvent.click(button('Save key'));
  await screen.findByText('Chat and background work');
  expect(calls[2]).toEqual(['PUT', '/integrations/keys/LOOKUP', { purpose: 'Example lookup', unattended: true }]);
  await fireEvent.click(button('Delete'));
  expect(calls).toHaveLength(3);
  await fireEvent.click(button('Yes, delete'));
  await screen.findByText(/No keys saved/);
  expect(calls[3]).toEqual(['DELETE', '/integrations/keys/LOOKUP', {}]);
});

it('warns when isolated commands are unavailable', async () => {
  vi.stubGlobal('fetch', async () => Response.json({ available: true, isolated: false, keys: [] }));
  render(Keys);
  await screen.findByText(/This installation cannot use keys yet/);
});
