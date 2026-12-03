import {fireEvent, render, screen, waitFor, cleanup} from '@testing-library/svelte';
import {afterEach, expect, it, vi} from 'vitest';
import SandboxServices from './SandboxServices.svelte';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('sends the key only to its write-only route with the reviewed revision', async () => {
  const op = {name:'preview', id:'sample', revision:'rev1', has_key:false, enabled:true, url:'https://api.example.com/render',
    auth_header:'Authorization', request_template:{text:'{{input}}'}, response_path:'', mime_type:'image/png',
    extension:'png', max_bytes:10000, timeout_seconds:30};
  const calls: {method: string; path: string; body: unknown}[] = [];
  vi.stubGlobal('fetch', vi.fn(async (path: string, options: RequestInit) => {
    const body = options.body ? JSON.parse(String(options.body)) : undefined;
    calls.push({method:options.method!, path, body});
    return new Response(JSON.stringify(options.method === 'GET' ? {services:[op], can_store_keys:true} : {service:{...op, has_key:true}}));
  }));
  render(SandboxServices);
  const details = screen.getByText('Sandbox services').closest('details')!;
  details.open = true;
  await fireEvent(details, new Event('toggle'));
  await fireEvent.click(await screen.findByRole('button', {name:'Set key'}));
  const input = screen.getByLabelText('New credential header value for preview') as HTMLInputElement;
  expect(input.type).toBe('password');
  await fireEvent.input(input, {target:{value:'Bearer test-only-secret'}});
  await fireEvent.submit(input.form!);
  await waitFor(() => expect(calls.filter(c => c.method !== 'GET')).toEqual([
    {method:'PUT', path:'/integrations/services/preview/key', body:{key:'Bearer test-only-secret',expected_revision:'rev1'}},
  ]));
  expect(input.value).toBe('');
  expect(details.textContent).not.toContain('Bearer test-only-secret');
});
