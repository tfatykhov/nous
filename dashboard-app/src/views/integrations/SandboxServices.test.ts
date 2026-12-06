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


it('saves an exact-target relay without a file request or output template', async () => {
  const writes: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (_path: string, options: RequestInit) => {
    if (options.method !== 'GET') writes.push(JSON.parse(String(options.body)));
    return new Response(JSON.stringify({services:[], can_store_keys:true}));
  }));
  render(SandboxServices);
  const details = screen.getByText('Sandbox services').closest('details')!;
  details.open = true;
  await fireEvent(details, new Event('toggle'));
  await fireEvent.click(await screen.findByRole('button', {name:'Add sandbox service'}));
  await fireEvent.change(screen.getByLabelText('Service mode'), {target:{value:'relay'}});
  expect(screen.queryByLabelText('Request template (JSON)')).toBeNull();
  expect(screen.queryByLabelText('Allowed POST targets, one per line')).toBeNull();
  await fireEvent.change(screen.getByLabelText('Provider access'), {target:{value:'paths'}});
  for (const [label, value] of [
    ['Name', 'gemini'], ['HTTPS origin', 'https://api.example.com'], ['CLI key variable', 'GEMINI_API_KEY'],
    ['CLI base URL variable', 'GOOGLE_GEMINI_BASE_URL'], ['Allowed POST targets, one per line', '/v1/test?alt=sse'],
  ]) await fireEvent.input(screen.getByLabelText(label, {exact:true}), {target:{value}});
  await fireEvent.click(screen.getByRole('button', {name:'Save service'}));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0]).toMatchObject({mode:'relay', relay_allow_get:false, relay_paths:['/v1/test?alt=sse'], enabled:false});
  expect(writes[0]).not.toHaveProperty('request_template');
});


it('allows GET-only relay access after the owner opts in', async () => {
  const op = {name:'models', mode:'relay', enabled:true, revision:'rev1', url:'https://api.example.com',
    auth_header:'Authorization', relay_key_env:'MODEL_API_KEY', relay_base_env:'MODEL_BASE_URL',
    relay_paths:['/generate'], max_bytes:1048576, timeout_seconds:30, has_key:true};
  const writes: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (_path: string, options: RequestInit) => {
    if (options.method !== 'GET') writes.push(JSON.parse(String(options.body)));
    return new Response(JSON.stringify({services:[op], can_store_keys:true}));
  }));
  render(SandboxServices);
  const details = screen.getByText('Sandbox services').closest('details')!;
  details.open = true;
  await fireEvent(details, new Event('toggle'));
  await fireEvent.click(await screen.findByRole('button', {name:'Edit models'}));
  const allow = screen.getByLabelText('Allow GET requests to any path on this provider origin') as HTMLInputElement;
  const paths = screen.getByLabelText('Allowed POST targets, one per line') as HTMLTextAreaElement;
  expect(allow.checked).toBe(false);
  expect(paths.required).toBe(true);
  await fireEvent.click(allow);
  expect(paths.required).toBe(false);
  await fireEvent.input(paths, {target:{value:''}});
  await fireEvent.click(screen.getByRole('button', {name:'Save service'}));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0]).toMatchObject({relay_allow_get:true, relay_paths:[], expected_revision:'rev1'});
});

it('saves an owner-defined job contract with the relay revision', async () => {
  const service = {name:'render', mode:'relay', enabled:true, revision:'rev1', url:'https://api.example.com',
    auth_header:'Authorization', relay_key_env:'MODEL_API_KEY', relay_base_env:'MODEL_BASE_URL',
    relay_paths:['/render'], max_bytes:1048576, timeout_seconds:30, has_key:true};
  const writes: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (_path: string, options: RequestInit) => {
    if (options.method !== 'GET') writes.push(JSON.parse(String(options.body)));
    return new Response(JSON.stringify({services:[service], can_store_keys:true}));
  }));
  render(SandboxServices);
  const details = screen.getByText('Sandbox services').closest('details')!;
  details.open = true;
  await fireEvent(details, new Event('toggle'));
  await fireEvent.click(await screen.findByRole('button', {name:'Edit render'}));
  const jobs = screen.getByLabelText('Allow resumable jobs on this relay') as HTMLInputElement;
  expect(jobs.disabled).toBe(true);
  await fireEvent.click(screen.getByLabelText('Allow GET requests to any path on this provider origin'));
  await fireEvent.click(jobs);
  await fireEvent.input(screen.getByLabelText('Launch POST path'), {target:{value:'/render'}});
  await fireEvent.input(screen.getByLabelText('Polling GET path'), {target:{value:'/operations/{id}'}});
  await fireEvent.click(screen.getByRole('button', {name:'Save service'}));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0]).toMatchObject({expected_revision:'rev1', job:{launch_path:'/render', poll_path:'/operations/{id}',
    id_path:'name', done_path:'done', done_value:true, result_path:'response', error_path:'error'}});
});

it.each(['methods', 'all'])('upgrades an existing job relay to %s without a fixed launch path', async access => {
  const service = {name:'render', mode:'relay', enabled:true, revision:'rev1', url:'https://api.example.com',
    auth_header:'Authorization', relay_key_env:'MODEL_API_KEY', relay_base_env:'MODEL_BASE_URL',
    relay_paths:['/render'], relay_allow_get:true, max_bytes:1048576, timeout_seconds:30, has_key:true,
    job:{launch_path:'/render', id_path:'name', poll_path:'/v1/{id}', done_path:'done', done_value:true, result_path:'output', error_path:'error'}};
  const writes: unknown[] = [];
  vi.stubGlobal('fetch', vi.fn(async (_path: string, options: RequestInit) => {
    if (options.method !== 'GET') writes.push(JSON.parse(String(options.body)));
    return new Response(JSON.stringify({services:[service], can_store_keys:true}));
  }));
  render(SandboxServices);
  const details = screen.getByText('Sandbox services').closest('details')!;
  details.open = true;
  await fireEvent(details, new Event('toggle'));
  await fireEvent.click(await screen.findByRole('button', {name:'Edit render'}));
  const selector = screen.getByLabelText('Provider access') as HTMLSelectElement;
  expect(selector.value).toBe('paths');
  await fireEvent.change(selector, {target:{value:access}});
  if (access === 'methods') {
    await fireEvent.input(screen.getByLabelText('Allowed HTTP methods'), {target:{value:'GET, PATCH'}});
  }
  expect(screen.queryByLabelText('Launch POST path')).toBeNull();
  expect(screen.queryByLabelText('Allowed POST targets, one per line')).toBeNull();
  await fireEvent.click(screen.getByRole('button', {name:'Save service'}));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0]).toMatchObject({expected_revision:'rev1', relay_methods:access === 'methods' ? ['GET','PATCH'] : ['*'],
    job:{poll_path:'/v1/{id}', id_path:'name'}});
  expect(writes[0]).not.toHaveProperty('job.launch_path');
  expect(writes[0]).not.toHaveProperty('relay_paths');
  expect(writes[0]).not.toHaveProperty('relay_allow_get');
});
