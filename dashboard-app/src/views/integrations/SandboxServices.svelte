<script lang="ts">
  import { Button } from '../../lib/ui/button';
  import { apiRequest } from '../../lib/api';
  import { problemText } from '../../lib/integrations';

  type Config = {
    name: string; url: string; auth_header: string; request_template: Record<string, unknown>;
    response_path: string; mime_type: string; extension: string; max_bytes: number; timeout_seconds: number; enabled: boolean;
  };
  type Service = Config & {id: string; revision: string; has_key: boolean};
  const base = '/integrations/services';
  const slot = '{{input}}';
  let services = $state<Service[]>([]);
  let loaded = $state(false);
  let canStoreKeys = $state(false);
  let busy = $state(false);
  let message = $state('');
  let editor = $state<Config | null>(null);
  let expected = $state<string | null>(null);
  let template = $state('');
  let target = $state<Service | null>(null);
  let action = $state<'key' | 'clear' | 'delete'>('key');
  let keyValue = $state('');

  async function refresh() {
    const result = await apiRequest<{services: Service[]; can_store_keys: boolean}>(base);
    services = result.services;
    canStoreKeys = result.can_store_keys;
    loaded = true;
  }

  async function load() {
    if (busy) return;
    busy = true;
    message = '';
    try { await refresh(); } catch (e) { message = problemText(e); } finally { busy = false; }
  }

  function closeForms() {
    target = null;
    keyValue = '';
    editor = null;
  }

  function edit(service?: Service) {
    closeForms();
    message = '';
    expected = service?.revision ?? null;
    editor = service ? {
      name: service.name, url: service.url, auth_header: service.auth_header, request_template: service.request_template,
      response_path: service.response_path, mime_type: service.mime_type, extension: service.extension,
      max_bytes: service.max_bytes, timeout_seconds: service.timeout_seconds, enabled: service.enabled,
    } : {name:'', url:'', auth_header:'Authorization', request_template:{text:slot}, response_path:'',
      mime_type:'image/png', extension:'png', max_bytes:1048576, timeout_seconds:30, enabled:false};
    template = JSON.stringify(editor.request_template, null, 2);
  }

  function select(service: Service, next: typeof action) {
    closeForms();
    message = '';
    target = service;
    action = next;
  }

  const servicePath = (name: string) => `${base}/${encodeURIComponent(name)}`;

  async function change(send: () => Promise<unknown>) {
    if (busy) return;
    busy = true;
    message = '';
    try {
      await send();
      closeForms();
      message = 'Saved.';
      await refresh();
    } catch (e) {
      message = problemText(e);
      // A stale edit needs the current list even when the save failed.
      try { await refresh(); } catch { /* keep the original action error */ }
    } finally { busy = false; }
  }

  function save() {
    if (!editor) return;
    let args;
    try { args = JSON.parse(template); } catch { message = 'Enter a valid JSON request template.'; return; }
    const {name, ...fields} = editor;
    void change(() => apiRequest(servicePath(name), 'PUT', {...fields, request_template:args, expected_revision:expected}));
  }

  function applyAction() {
    if (!target) return;
    const {name, revision} = target;
    const secret = keyValue;
    keyValue = '';
    const proof = {expected_revision:revision};
    if (action === 'key') void change(() => apiRequest(`${servicePath(name)}/key`, 'PUT', {...proof, key:secret}));
    else if (action === 'clear') void change(() => apiRequest(`${servicePath(name)}/key`, 'DELETE', proof));
    else void change(() => apiRequest(servicePath(name), 'DELETE', proof));
  }
</script>

<details class="card mt-4 p-4" ontoggle={(e) => {
  if (e.currentTarget.open) { if (!loaded) void load(); }
  else closeForms();
}}>
  <summary class="cursor-pointer font-semibold">Sandbox services</summary>
  <p class="my-2">Configure an HTTPS operation for a granted sandbox task. Nous keeps the API key on the host and delivers the result as a file.</p>
  {#if message}<p role="status">{message}</p>{/if}
  {#if loaded && !canStoreKeys}
    <p>Set <code>NOUS_MCP_CLIENT_KEY_FILE</code> to the mounted host encryption key to enable key entry.</p>
  {/if}
  <div class="grid gap-2">
    {#each services as service (service.name)}
      <div class="flex flex-wrap items-center gap-2">
        <strong>{service.name}</strong>
        <span>{service.enabled ? 'Enabled' : 'Disabled'}, {service.has_key ? 'Key stored' : 'No key'}</span>
        <Button size="sm" variant="outline" disabled={busy} onclick={() => edit(service)}>Edit {service.name}</Button>
        <Button size="sm" variant="outline" disabled={busy || !canStoreKeys} onclick={() => select(service, 'key')}>{service.has_key ? 'Replace key' : 'Set key'}</Button>
        {#if service.has_key}<Button size="sm" variant="outline" disabled={busy} onclick={() => select(service, 'clear')}>Remove key</Button>{/if}
        <Button size="sm" variant="outline" disabled={busy} onclick={() => select(service, 'delete')}>Delete {service.name}</Button>
      </div>
    {/each}
  </div>
  {#if editor}
    <form class="my-3 grid gap-3" onsubmit={(e) => {e.preventDefault(); save();}}>
      <label>Name <input required disabled={busy || expected !== null} pattern={'[a-z][a-z0-9_]{0,19}'} bind:value={editor.name} /></label>
      <label>HTTPS endpoint <input required type="url" bind:value={editor.url} /></label>
      <label>Credential header name <input required bind:value={editor.auth_header} /></label>
      <label>Request template (JSON) <textarea required rows="5" class="block w-full font-mono" bind:value={template}></textarea></label>
      <p>Use <code>{slot}</code> once as a whole text value. Keep credentials out of the template.</p>
      <label>Base64 response field <input bind:value={editor.response_path} placeholder="images.0.data" /></label>
      <p>Leave the field empty for a raw binary response.</p>
      <label>File extension <input required bind:value={editor.extension} /></label>
      <label>Response MIME type <input required bind:value={editor.mime_type} /></label>
      <label>Maximum output bytes <input required type="number" min="1" max="10485760" bind:value={editor.max_bytes} /></label>
      <label>Timeout (seconds) <input required type="number" min="1" max="120" bind:value={editor.timeout_seconds} /></label>
      <label><input type="checkbox" bind:checked={editor.enabled} /> Enabled</label>
      <p>Changing the endpoint or header clears the stored key. Definition changes and key rotation require a new goal grant.</p>
      <div><Button type="submit" disabled={busy}>Save service</Button>
        <Button type="button" variant="outline" disabled={busy} onclick={closeForms}>Cancel</Button></div>
    </form>
  {:else if target}
    <form class="my-3 grid gap-2" onsubmit={(e) => {e.preventDefault(); applyAction();}}>
      {#if action === 'key'}
        <label>New credential header value for {target.name}
          <input type="password" required autocomplete="new-password" bind:value={keyValue} />
        </label>
        <p>Include the authorization scheme if required, for example <code>Bearer</code> followed by a space and the key.</p>
      {:else}
        <p>{action === 'clear' ? 'Remove the stored key for' : 'Delete the operation and its key for'} {target.name}?</p>
      {/if}
      <div><Button type="submit" disabled={busy}>{action === 'key' ? 'Store key' : 'Confirm removal'}</Button>
        <Button type="button" variant="outline" disabled={busy} onclick={closeForms}>Cancel</Button></div>
    </form>
  {:else}
    <div class="mt-3 flex gap-2">
      <Button size="sm" disabled={busy} onclick={() => edit()}>Add sandbox service</Button>
      <Button size="sm" variant="outline" disabled={busy} onclick={() => void load()}>Refresh services</Button>
    </div>
  {/if}
</details>
