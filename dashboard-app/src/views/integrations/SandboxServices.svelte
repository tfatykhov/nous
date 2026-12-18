<script lang="ts">
  import { Button } from '../../lib/ui/button';
  import { apiRequest } from '../../lib/api';
  import { problemText } from '../../lib/integrations';

  type JobConfig = {
    launch_path?: string; id_path: string; poll_path: string; done_path: string;
    done_value: boolean | string; result_path: string; error_path: string;
  };
  type Config = {
    job?: JobConfig | null;
    mode: 'file' | 'relay' | 'file_and_relay'; relay_key_env: string; relay_base_env: string;
    relay_paths: string[]; relay_allow_get: boolean; relay_methods?: string[];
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
  let relayTargets = $state('');
  let access = $state<'methods' | 'all' | 'paths'>('methods');
  let methodText = $state('GET');
  const methods = $derived(methodText.toUpperCase().split(/[\s,]+/).filter(Boolean));
  const canPoll = $derived(access === 'all' || (access === 'methods' ? methods.includes('GET') : editor?.relay_allow_get));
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
      mode: service.mode ?? 'file', relay_key_env: service.relay_key_env ?? '', relay_base_env: service.relay_base_env ?? '',
      job: service.job ? {...service.job} : null,
      relay_allow_get: service.relay_allow_get ?? false, relay_paths: service.relay_paths ?? [], name: service.name, url: service.url, auth_header: service.auth_header, request_template: service.request_template ?? {text:slot},
      response_path: service.response_path, mime_type: service.mime_type ?? 'image/png', extension: service.extension ?? 'png',
      max_bytes: service.max_bytes, timeout_seconds: service.timeout_seconds, enabled: service.enabled,
    } : {mode:'file', relay_key_env:'', relay_base_env:'', relay_paths:[], relay_allow_get:false, name:'', url:'', auth_header:'Authorization', request_template:{text:slot}, response_path:'',
      mime_type:'image/png', extension:'png', max_bytes:1048576, timeout_seconds:30, enabled:false};
    const granted = service?.relay_methods ?? [];
    access = 'methods';
    if (granted.includes('*')) access = 'all';
    else if (service && (service.mode ?? 'file') !== 'file' && !granted.length) access = 'paths';
    methodText = granted.length && access === 'methods' ? granted.join(', ') : 'GET';
    relayTargets = editor.relay_paths.join('\n');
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
    const {name, mode, url, auth_header, max_bytes, timeout_seconds, enabled} = editor;
    const fields: Record<string, unknown> = {mode, url, auth_header, max_bytes, timeout_seconds, enabled};
    if (mode !== 'relay') {
      try { fields.request_template = JSON.parse(template); } catch { message = 'Enter a valid JSON request template.'; return; }
      fields.response_path = editor.response_path;
      fields.extension = editor.extension;
      fields.mime_type = editor.mime_type;
    }
    if (mode !== 'file') {
      fields.relay_key_env = editor.relay_key_env;
      fields.relay_base_env = editor.relay_base_env;
      if (access === 'paths') {
        fields.relay_allow_get = editor.relay_allow_get;
        fields.relay_paths = relayTargets.split('\n').map(path => path.trim()).filter(Boolean);
      } else {
        if (access === 'methods' && (!methods.length || methods.some(m => !/^[A-Z][A-Z0-9-]{0,31}$/.test(m) || ['CONNECT','TRACE','TRACK'].includes(m)))) {
          message = 'Enter HTTP methods such as GET, POST or PATCH.';
          return;
        }
        fields.relay_methods = access === 'all' ? ['*'] : [...new Set(methods)];
      }
      if (editor.job) {
        if (!canPoll) { message = 'Allow GET to poll resumable jobs.'; return; }
        const {launch_path, ...mapping} = editor.job;
        fields.job = access === 'paths' ? {...mapping, launch_path} : mapping;
      }
    }
    void change(() => apiRequest(servicePath(name), 'PUT', {...fields, expected_revision:expected}));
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

<details class="services" ontoggle={(e) => {
  if (e.currentTarget.open) { if (!loaded) void load(); }
  else closeForms();
}}>
  <summary class="cursor-pointer font-semibold">Sandbox services</summary>
  <p class="my-2">Configure a file service or an HTTPS relay for sandbox tasks. Nous keeps the provider credential on the host.</p>
  {#if message}<p role="status">{message}</p>{/if}
  {#if loaded && !canStoreKeys}
    <p>Set <code>NOUS_MCP_CLIENT_KEY_FILE</code> to the mounted host encryption key to enable key entry.</p>
  {/if}
  <div class="grid gap-2">
    {#each services as service (service.name)}
      <div class="service-row">
        <strong>{service.name}</strong>
        <span>{service.enabled ? 'Enabled' : 'Disabled'}, {service.has_key ? 'Key stored' : 'No key'}{service.mode === 'relay' || service.mode === 'file_and_relay' ? ', Relay configured' : ''}</span>
        <Button size="sm" variant="outline" disabled={busy} onclick={() => edit(service)}>Edit {service.name}</Button>
        <Button size="sm" variant="outline" disabled={busy || !canStoreKeys} onclick={() => select(service, 'key')}>{service.has_key ? 'Replace key' : 'Set key'}</Button>
        {#if service.has_key}<Button size="sm" variant="outline" disabled={busy} onclick={() => select(service, 'clear')}>Remove key</Button>{/if}
        <Button size="sm" variant="outline" disabled={busy} onclick={() => select(service, 'delete')}>Delete {service.name}</Button>
      </div>
    {/each}
  </div>
  {#if editor}
    <form class="editor" onsubmit={(e) => {e.preventDefault(); save();}}>
      <fieldset class="fields"><legend>Connection</legend>
        <label>Name <input required disabled={busy || expected !== null} pattern={'[a-z][a-z0-9_]{0,19}'} bind:value={editor.name} /></label>
        <label>Service mode <select bind:value={editor.mode}>
          <option value="file">File service</option><option value="relay">CLI relay</option>
          <option value="file_and_relay">File service and CLI relay</option>
        </select></label>
        <label>{editor.mode === 'relay' ? 'HTTPS origin' : 'HTTPS endpoint'} <input required type="url" bind:value={editor.url} /></label>
        <label>Credential header name <input required bind:value={editor.auth_header} /></label>
      </fieldset>
      {#if editor.mode !== 'file'}
        <fieldset class="fields"><legend>Relay access</legend>
          <p>Each member run can make up to 32 direct requests per credential.</p>
          <label>CLI key variable <input required bind:value={editor.relay_key_env} placeholder="GEMINI_API_KEY" /></label>
          <label>CLI base URL variable <input required bind:value={editor.relay_base_env} placeholder="GOOGLE_GEMINI_BASE_URL" /></label>
          <label>Provider access <select bind:value={access}>
            <option value="methods">Selected HTTP methods on any path</option>
            <option value="all">All HTTP methods on any path</option>
            <option value="paths">Exact POST targets and optional GET</option>
          </select></label>
          {#if access === 'methods'}
            <label>Allowed HTTP methods <input required bind:value={methodText} placeholder="GET, POST, PATCH" /></label>
          {:else if access === 'all'}
            <p>Members can read, create, change or delete resources wherever this credential permits on the provider origin.</p>
          {:else}
            <label class="check"><input type="checkbox" bind:checked={editor.relay_allow_get} disabled={!!editor.job} /> Allow GET requests to any path on this provider origin</label>
            <label>Allowed POST targets, one per line <textarea required={!editor.relay_allow_get} rows="3" bind:value={relayTargets}></textarea></label>
          {/if}
          <label class="check"><input type="checkbox" disabled={!canPoll && !editor.job} checked={!!editor.job} onchange={e => {
            if (!editor) return;
            editor.job = e.currentTarget.checked ? {launch_path:'', id_path:'name', poll_path:'',
              done_path:'done', done_value:true, result_path:'response', error_path:'error'} : null;
          }} /> Allow resumable jobs on this relay</label>
          {#if !canPoll}<p>Allow GET to poll resumable jobs.</p>{/if}
        </fieldset>
        {#if editor.job}
          <fieldset class="fields">
            <legend>Provider job contract</legend>
            {#if access === 'paths'}
              <label>Launch POST path <input required bind:value={editor.job.launch_path} placeholder="/v1/render" /></label>
            {:else}
              <p>The member supplies a permitted launch method and path when starting each job.</p>
            {/if}
            <label>Job ID field <input required bind:value={editor.job.id_path} /></label>
            <label>Polling GET path <input required bind:value={editor.job.poll_path} placeholder={'/v1/operations/{id}'} /></label>
            <label>Completion field <input required bind:value={editor.job.done_path} /></label>
            <label>Completion value <input required value={String(editor.job.done_value ?? true)} oninput={e => {
              if (editor?.job) editor.job.done_value = e.currentTarget.value === 'true' ? true :
                e.currentTarget.value === 'false' ? false : e.currentTarget.value;
            }} /></label>
            <label>Result field <input required bind:value={editor.job.result_path} /></label>
            <label>Error field <input required bind:value={editor.job.error_path} /></label>
            <p>Use dotted field names for nested JSON. Only the selected result is returned to the member.</p>
          </fieldset>
        {/if}
      {/if}
      {#if editor.mode !== 'relay'}
      <fieldset class="fields"><legend>File request and response</legend>
        <label>Request template (JSON) <textarea required rows="5" class="block w-full font-mono" bind:value={template}></textarea></label>
        <p>Use <code>{slot}</code> once as a whole text value. Keep credentials out of the template.</p>
        <label>Base64 response field <input bind:value={editor.response_path} placeholder="images.0.data" /></label>
        <p>Leave the field empty for a raw binary response.</p>
        <label>File extension <input required bind:value={editor.extension} /></label>
        <label>Response MIME type <input required bind:value={editor.mime_type} /></label>
      </fieldset>
      {/if}
      <fieldset class="fields"><legend>Run limits</legend>
        <label>Maximum output bytes <input required type="number" min="1" max="10485760" bind:value={editor.max_bytes} /></label>
        <label>Timeout (seconds) <input required type="number" min="1" max="120" bind:value={editor.timeout_seconds} /></label>
      </fieldset>
      <label class="check"><input type="checkbox" bind:checked={editor.enabled} /> Enabled</label>
      <p>Changing the endpoint or header clears the stored key. Definition changes and key rotation require a new goal grant.</p>
      <div class="actions"><Button type="submit" disabled={busy}>Save service</Button>
        <Button type="button" variant="outline" disabled={busy} onclick={closeForms}>Cancel</Button></div>
    </form>
  {:else if target}
    <form class="editor" onsubmit={(e) => {e.preventDefault(); applyAction();}}>
      {#if action === 'key'}
        <label>New credential header value for {target.name}
          <input type="password" required autocomplete="new-password" bind:value={keyValue} />
        </label>
        <p>Include the authorization scheme if required, for example <code>Bearer</code> followed by a space and the key.</p>
      {:else}
        <p>{action === 'clear' ? 'Remove the stored key for' : 'Delete the operation and its key for'} {target.name}?</p>
      {/if}
      <div class="actions"><Button type="submit" disabled={busy}>{action === 'key' ? 'Store key' : 'Confirm removal'}</Button>
        <Button type="button" variant="outline" disabled={busy} onclick={closeForms}>Cancel</Button></div>
    </form>
  {:else}
    <div class="mt-3 flex gap-2">
      <Button size="sm" disabled={busy} onclick={() => edit()}>Add sandbox service</Button>
      <Button size="sm" variant="outline" disabled={busy} onclick={() => void load()}>Refresh services</Button>
    </div>
  {/if}
</details>

<style>
  .services {
    min-width: 0;
    margin: 1rem 0;
    padding: 1rem 1.25rem;
    color: var(--text);
    background: var(--surface);
    border: var(--card-border);
    border-radius: var(--card-radius);
    box-shadow: var(--card-shadow);
  }
  summary { display: list-item; list-style: disclosure-closed inside; padding-block: 0.5rem; }
  details[open] > summary { list-style-type: disclosure-open; }
  .services p { max-width: 72ch; color: var(--muted); font-size: 0.875rem; overflow-wrap: anywhere; }
  .service-row, .actions { display: flex; align-items: center; flex-wrap: wrap; gap: 0.5rem; }
  .service-row { border-top: 1px solid var(--field-border); padding-block: 0.75rem; }
  .service-row span { font-size: 0.875rem; color: var(--muted); }
  .editor { display: grid; gap: 1rem; max-width: 44rem; margin-block: 1rem; }
  .fields { display: grid; min-width: 0; gap: 0.75rem 1rem; }
  .fields legend { margin-bottom: 0.5rem; font-weight: 650; }
  .editor label { display: grid; gap: 0.25rem; min-width: 0; font-size: 0.875rem; }
  .editor input:not([type="checkbox"]), .editor select, .editor textarea {
    width: 100%; min-width: 0; min-height: 2.75rem; padding: 0.5rem 0.625rem;
    color: var(--text); background-color: var(--surface);
    border: 1px solid var(--field-border); border-radius: var(--radius-sm);
    font-size: 1rem;
  }
  .editor select { padding-right: 2.5rem; }
  .editor textarea { resize: vertical; font-family: var(--font-mono); }
  .editor label.check { display: flex; align-items: center; gap: 0.625rem; min-height: 2.75rem; }
  .check input { width: 1.125rem; height: 1.125rem; flex: none; }
  .editor :disabled { opacity: 0.65; cursor: not-allowed; }
  summary:focus-visible, .editor :is(input, select, textarea):focus-visible {
    outline: 2px solid var(--focus-ring); outline-offset: 2px;
  }
  @media (min-width: 48rem) {
    .fields { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .fields > p, .fields > .check, .fields > label:has(textarea), .fields > label:has(input[type="url"]) { grid-column: 1 / -1; }
  }
</style>
