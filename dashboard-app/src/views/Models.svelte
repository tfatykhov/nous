<script lang="ts">
  import { routeHref } from '$lib/router';
  import { onMount, tick } from 'svelte';
  import { fmtUtc } from '$lib/harness';
  import { Button } from '$lib/ui/button';
  import { readModels, saveModels, discover, presets, empty, id, result, price, seconds,
    type Profile, type Server, type Model, type Answer, type Job } from '$lib/providers';
  import { apiRequest, type ApiAnswerError } from '$lib/api';
  import ChatGPT from './ChatGPT.svelte';
  import SearchModel from './SearchModel.svelte';

  let { setup = false }: { setup?: boolean } = $props();
  let saved = $state<Answer>();
  let draft = $state<Profile>({ servers: [], models: [], choices: {}, default: '', claude: true });
  let keys = $state<Record<string,string>>({});
  let listed = $state<Record<string,Model[]>>({});
  let busy = $state(false);
  let baseline = $state('');
  let newKey = $state('');
  let place = $state('');
  let filter = $state<Record<string,string>>({});
  let typed = $state<Record<string,string>>({});
  const dirty = $derived(JSON.stringify(draft) !== baseline || Object.keys(keys).length > 0 || Object.values(typed).some(v => v.trim()));
  let error = $state('');
  let message = $state('');
  let preset = $state('OpenAI');
  let name = $state('openai');
  let address = $state(presets.OpenAI);
  const groups = $derived([...new Set(saved?.jobs.map(j => j.group))]);
  const liveClaude = $derived(draft.claude && saved?.claude ? saved.claudeModels.filter(m => m.startsWith('claude-') && !m.includes('/')) : []);
  const regular = $derived([...liveClaude, ...draft.models.filter(m => m.enabled && draft.servers.some(s => s.name === m.server && s.enabled)).map(id)]);
  const planModels = $derived(saved?.plan?.models?.map(model => 'ChatGPT/' + model.slug) ?? []);
  const enabled = $derived([...regular, ...planModels]);
  const planChat = $derived(draft.choices.chat?.model?.startsWith('ChatGPT/') ? draft.choices.chat.model : '');
  function choices(job: Job) {
    return ['mcp', 'file_analysis', 'pdf_transcription'].includes(job.id) ||
      draft.choices[job.id].local_only || draft.choices[job.group].local_only ? regular : enabled;
  }
  const forbidden = 'Open through the login proxy with owner access to read and change saved models.';
  const destination = (model: string) => model.startsWith('ChatGPT/') ? 'OpenAI via your ChatGPT plan' : draft.servers.find(s => model.startsWith(s.name + '/'))?.address ?? (model === 'auto' ? 'Automatic choice' : 'Anthropic');
  const uses = (targets: string[]) => saved?.jobs.filter(j => targets.includes(j.model) || targets.includes(j.backup ?? '')).map(j => j.label) ?? [];
  const conflicts = $derived(saved?.jobs.filter(j => {
    if (!liveClaude.length && !enabled.length && j.model.startsWith('claude-')) return false;
    const own = draft.choices[j.id];
    const group = draft.choices[j.group];
    const model = own.model || group.model || draft.default || j.model;
    const backup = own.fallback || group.fallback;
    return (j.available && model !== 'auto' && !enabled.includes(model)) ||
      (backup && backup !== 'stop' && !enabled.includes(backup));
  }) ?? []);

  function normalize(data: Answer) {
    const profile = $state.snapshot(data.profile);
    for (const job of data.jobs) {
      profile.choices[job.group] ??= empty();
      profile.choices[job.id] ??= empty();
    }
    if (data.search) profile.choices.embedding ??= empty();
    return profile;
  }

  function show(data: Answer) {
    draft = normalize(data);
    baseline = JSON.stringify(draft);
    saved = data;
    keys = {};
    typed = {};
  }

  async function run(where: string, action: () => Promise<void>) {
    if (busy) return;
    const control = document.activeElement;
    busy = true;
    message = error = '';
    place = where;
    try { await action(); }
    catch (e) {
      const err = e as ApiAnswerError;
      error = err.status === 403 ? forbidden : (err.body as {error?: string})?.error ?? 'Could not reach Nous. Try again.';
      if (error.startsWith('Models changed.')) error += ' Reloading will lose your unsaved edits.';
    } finally {
      busy = false;
      await tick();
      if (control instanceof HTMLElement && control !== document.body && control.isConnected && !control.matches(':disabled')) {
        control.focus({preventScroll:true});
      } else if (control !== document.body) {
        document.getElementById('models-feedback')?.focus({preventScroll:true});
      }
    }
  }
  function read() { void run('read', async () => show(await readModels())); }
  onMount(read);

  function save(test?: string) {
    if (!saved || busy) return;
    for (const server of draft.servers) if (typed[server.name]?.trim()) addModel(server.name);
    const revision = saved.revision;
    void run(test ?? 'jobs', async () => {
      show(await saveModels(revision, draft, keys, test));
      message = test ? 'Test finished. Review the results above.' : 'Saved. The next call uses these choices.';
    });
  }

  function addServer() {
    if (!saved || busy) return;
    const key = name.trim();
    place = 'add';
    message = '';
    if (key === 'claude' || !/^[a-z][a-z0-9_-]{0,30}$/.test(key) || draft.servers.some(s => s.name === key)) {
      error = 'Use a new short name starting with a lowercase letter.'; return;
    }
    // Adding a server must not publish other edits the owner has not saved yet.
    const revision = saved.revision;
    const profile = $state.snapshot(saved.profile);
    profile.servers.push({ name: key, address: address.trim(), enabled: true, free: false });
    void run('add', async () => {
      const data = await saveModels(revision, profile, newKey ? { [key]: newKey } : {});
      const created = data.profile.servers.find(s => s.name === key);
      if (!created) throw new Error();
      saved = data;
      baseline = JSON.stringify(normalize(data));
      draft.servers.push({ ...created });
      name = address = newKey = '';
      preset = 'Other';
      place = key;
      await list(key);
      await tick();
      document.getElementById('server-' + key)?.scrollIntoView?.({block:'nearest'});
    });
  }

  async function list(server: string) {
    listed[server] = (await discover(server)).models;
    filter[server] = '';
    message = listed[server].length ? 'Choose models and save your selection.' : 'No models listed. Enter a model name below.';
  }
  function loadModels(s: Server) {
    void run(s.name, () => list(s.name));
  }
  function addModel(server: string, model?: Model) {
    const value = model ?? { server, name: typed[server]?.trim(), context: null, output: null, input_price: null, output_price: null, enabled: true };
    if (!value.name) return;
    if (!draft.models.some(m => id(m) === id(value))) draft.models.push({ ...value });
    if (!model) typed[server] = '';
  }
  function removeServer(name: string) {
    draft.models = draft.models.filter(m => m.server !== name);
    draft.servers = draft.servers.filter(s => s.name !== name);
    delete keys[name]; delete listed[name]; delete typed[name];
    void tick().then(() => document.getElementById('new-provider')?.focus({preventScroll:true}));
  }
  function backups(job: Job, current: string, limit: number | null) {
    return choices(job).filter(target => target !== current && (!limit ||
      (saved?.probes[current]?.seconds ?? 0) + (saved?.probes[target]?.seconds ?? 0) < limit));
  }
</script>

{#snippet feedback(at: string)}
  {#if place === at}
    {#if error}<p class="warn" role="alert" tabindex="-1" id="models-feedback">{error}</p>
    {:else if message}<p role="status" tabindex="-1" id="models-feedback">{message}</p>{/if}
  {/if}
{/snippet}

{#snippet removed(target: string)}
  {#if target && target !== 'stop' && !enabled.includes(target)}
    <option disabled value={target}>Removed: {target}. Choose another</option>
  {/if}
{/snippet}

{#snippet editor(job: Job)}
  {@const c = draft.choices[job.id]}
  {@const current = c.model || draft.choices[job.group].model || draft.default || job.model}
  {@const limit = c.timeout || job.limit}
  {@const speed = saved?.probes[current]?.seconds}
  {@const model = draft.models.find(m => id(m) === current)}
  {@const resting = !liveClaude.length && !enabled.length && current.startsWith('claude-')}
  {@const missing = !resting && current !== 'auto' && !enabled.includes(current)}
  {@const detail = !resting && !missing && (job.needsTools || job.id === 'file_analysis' || c.model || c.fallback || c.local_only || c.timeout || job.counts.failures || job.counts.trimmed ||
    (model && limit && (!speed || speed >= limit)))}
  <div class="job" class:compact={!detail}>
    <div>
      <h3>{job.label}</h3>
      {#if resting}<span>Paused</span>
      {:else if !missing}<span>{current} {current.includes('/') ? 'at ' + destination(current) : ''}</span>{/if}
      {#if detail}
      {#if job.backup && enabled.includes(job.backup) && job.model === current}<p>On failure, {job.backup} at {destination(job.backup)}</p>{/if}
      <p>{job.effect}</p>
      {#if model && job.needsTools && saved?.probes[current]?.tools !== true}
        <p class="warn">{saved?.probes[current]?.tools === false ? 'This model refused a tool call.' : 'Tool support is unknown. Test this model before relying on it.'}</p>
      {/if}
      {#if model && job.id === 'file_analysis' && saved?.probes[current]?.images !== true}
        <p class="warn">This model may be unable to read images. Choose a model that passed the image test.</p>
      {/if}
      {#if model && job.id === 'chat' && saved?.probes[current]?.stream === false}
        <p>Replies appear all at once because this server refused streaming.</p>
      {/if}
      {#if job.group === 'Checks'}<p>A weaker model can miss a risk or make the wrong call.</p>{/if}
      {#if ['outcome_detector','sleep_contradiction','outside_judge','brief_judge'].includes(job.id)}
        <p>A model that reviews its own work may repeat the same mistake.</p>
      {/if}
      {#if job.counts.failures}
        <p class="warn">Last day. {job.counts.failures} failures, {job.counts.timeouts} timeouts, {job.counts.fallbacks} fallbacks.</p>
      {/if}
      {#if job.counts.trimmed}
        <p class="warn">Last day. {job.counts.trimmed} requests went out without some tools, because they did not fit into the model's context.</p>
      {/if}
      {/if}
    </div>
    <div class="fields">
      <label>
        <select aria-label={'Model for ' + job.label} disabled={resting} bind:value={c.model}>
          <option value="">{missing && !c.model ? 'Removed: ' + current + '. Choose another' : 'Use the usual choice'}</option>
          {#if !resting}{@render removed(c.model)}{/if}
          {#each choices(job) as target}<option value={target}>{saved?.plan?.models?.find(m => 'ChatGPT/' + m.slug === target)?.name ?? target}</option>{/each}
        </select>
        {#if current.startsWith('ChatGPT/')}<span>Using ChatGPT plan · <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer">Manage usage</a></span>{/if}
      </label>
      {#if detail}
        <label>If this fails
          <select bind:value={c.fallback}>
            <option value="">{current.startsWith('ChatGPT/') ? 'Group backup or stop' : 'Use the default if available'}</option><option value="stop">Stop</option>
            {@render removed(c.fallback)}
            {#each backups(job,current,limit) as target}<option>{target}</option>{/each}
          </select>
        </label>
        <label class="check"><input type="checkbox" bind:checked={c.local_only}/> Keep this job at home even on failure</label>
        {#if c.local_only && !model}<p class="warn">Choose a home model to keep this job at home.</p>{/if}
        {#if c.local_only && ['chat', 'subtask'].includes(job.id)}<p class="warn">This covers the replies only. Memory jobs and checks read the same text with their own models. Choose home models for them too to keep all of it at home.</p>{/if}
        {#if job.adjustable}
          <label>Time limit in seconds<input type="number" min="0.01" max="600" step="any" placeholder={String(job.limit)} bind:value={c.timeout}/></label>
        {/if}
        {#if limit && !speed && model}<p>No timed answer yet. This check waits {seconds(limit)}.</p>{/if}
        {#if speed && limit}
          <p class:warn={speed >= limit}>Answers in about {seconds(speed)}. This job waits {seconds(limit)}.
          {#if speed >= limit}This check will usually time out. Increase the limit or choose a faster model.{/if}</p>
        {/if}
        {#if current.includes('/')}
          <p>Text goes to {destination(current)}.</p>
          {#if !model?.context}<p>Context size unknown. Long requests may fail.</p>
          {:else if model.context < 8192}<p class="warn">This model may not fit long requests.</p>{/if}
          {#if limit && speed && speed >= limit}<p>No time remains for a second model.</p>{/if}
          {#if saved?.probes[current]?.schema == null}<p>Support for required forms is unknown.</p>{/if}
        {/if}
      {/if}
    </div>
  </div>
{/snippet}

<div class="models">
  {#if setup}
    <p>Save a ChatGPT chat model or add a server and save a tested default model. Search can wait until later.</p>
    {#if saved?.profile.default && saved.probes[saved.profile.default]?.seconds}
      <p>{saved.profile.default} passed its test. Finish setup to start chat and background work.</p>
      <Button class="min-h-11" disabled={busy || dirty} onclick={() => run('jobs', async () => {
        await apiRequest('/owner/finish', 'POST');
        location.reload();
      })}>{busy ? 'Working…' : 'Finish setup'}</Button>
    {:else if !saved?.profile.default && planChat && planChat === saved?.profile.choices.chat?.model}
      <p>Finish setup sends a short test to your ChatGPT plan. Other work needs separate permission.</p>
      <Button class="min-h-11" disabled={busy || dirty} onclick={() => run('jobs', async () => {
        await apiRequest('/owner/finish', 'POST');
        location.reload();
      })}>{busy ? 'Testing…' : 'Finish setup'}</Button>
    {:else}
      <p role="status">No model chosen yet. Work is paused.</p>
    {/if}
  {:else}
    <a href={routeHref('settings')}>Settings</a>
    <h1 class="page-h1">Models</h1>
  {/if}
  <p>Choose which servers receive your requests and files. Jobs can include your profile, chat, memories, email and information remembered from mail.</p>
  {#if !saved}
    {#if error === forbidden}
      <section><h2>Owner access needed</h2><p role="status">{error}</p>
        <p>Set the owner secret digest on the server and have your login proxy send the matching secret. You can also choose a server and model in the environment before first start.</p>
      </section>
    {:else if error}
      <section><h2>Could not read the models</h2><Button class="min-h-11" onclick={read}>Try again</Button></section>
    {:else}<p role="status">Reading models…</p>{/if}
  {:else if saved.invalid}
    <p role="alert">Nous could not read the saved model settings. It left them untouched and is using the original Claude settings. Repair the saved settings on the server before editing.</p>
  {:else}
    {#if saved.ignored}<p class="warn">The saved choice takes priority over the different environment setting.</p>{/if}
    {#if saved.missing.length}
      <section><h2>Saved choices that cannot run</h2>
        {#each saved.missing as missing}<p>{missing}</p>{/each}
      </section>
    {/if}
    <fieldset disabled={busy}>
      {#if saved.plan}
        <section>
          <ChatGPT plan={saved.plan} changed={plan => { if (saved) saved.plan = plan; }} selected={planChat}
            choose={model => { draft.choices.chat.model = model; }} />
        </section>
      {/if}
      <section>
        <h2>Servers and models</h2>
        {#if !saved.canStoreKeys}<p>To save a key here, mount the host credential file and set NOUS_MCP_CLIENT_KEY_FILE. Servers without keys work now.</p>{/if}
        <div class="server">
          <label class="check"><input type="checkbox" checked={saved.claude && draft.claude} disabled={!saved.claude}
            onchange={(event) => { draft.claude = event.currentTarget.checked; }}/> Claude</label>
          <p>{saved.claude ? 'Uses your existing Anthropic sign-in.' : 'Set Anthropic credentials on the server to use Claude.'}</p>
        </div>
        {#each draft.servers as server (server.name)}
          {@const original = saved.profile.servers.find(s => s.name === server.name)}
          {@const models = draft.models.filter(m => m.server === server.name)}
          <div class="server" id={"server-" + server.name}>
            <div class="line"><h3>{server.name}</h3>
              <label class="check"><input type="checkbox" bind:checked={server.enabled}/> Enabled</label>
              <Button class="min-h-11" variant="outline" onclick={() => removeServer(server.name)}>Remove server</Button>
            </div>
            <div class="fields">
              <label>Server address<input type="url" bind:value={server.address}/></label>
              {#if saved.canStoreKeys}
                <label>{saved.keys.includes(server.name) ? 'Replace key' : 'Optional key'}
                  <input type="text" class="secret" autocomplete="off" spellcheck="false" value={keys[server.name] ?? ''}
                    oninput={(e) => { if (e.currentTarget.value) keys[server.name] = e.currentTarget.value; else delete keys[server.name]; }}/>
                </label>
              {/if}
              {#if saved.keys.includes(server.name)}
                <p>Key saved. Changing the address clears it.</p>
                <Button class="min-h-11" variant="outline" onclick={() => keys[server.name] = ''}>{keys[server.name] === '' ? 'Key will be removed' : 'Remove key'}</Button>
              {/if}
              <label class="check"><input type="checkbox" bind:checked={server.free}/> Runs at home and is free</label>
            </div>
            {@render feedback(server.name)}
            {#if original?.address === server.address && original.enabled && server.enabled}
              <Button class="min-h-11" variant="outline" onclick={() => loadModels(server)}>List models</Button>
              {#if (listed[server.name]?.length ?? 0) > 10}
                <label>Search models<input type="search" bind:value={filter[server.name]}/></label>
              {/if}
              {#each (listed[server.name] ?? []).filter(m => m.name.toLowerCase().includes((filter[server.name] ?? '').toLowerCase())) as offered}
                <label class="check"><input type="checkbox" checked={models.some(m => m.name === offered.name)}
                  onchange={(e) => { if (e.currentTarget.checked) addModel(server.name, offered); else draft.models = draft.models.filter(m => id(m) !== id(offered)); }}/> {offered.name}</label>
              {/each}
            {/if}
            <div class="line">
              <label>Model name<input bind:value={typed[server.name]} /></label>
              <Button class="min-h-11" variant="outline" onclick={() => addModel(server.name)}>Add model</Button>
            </div>
            {#each models as m (m.name)}
              {@const probe = saved.probes[id(m)]}
              <div class="model">
                <div class="line"><h3>{m.name}</h3>
                  <label class="check"><input type="checkbox" bind:checked={m.enabled}/> Enabled</label>
                  <Button class="min-h-11" variant="outline" onclick={() => draft.models = draft.models.filter(row => row !== m)}>Remove model</Button>
                </div>
                <div class="fields">
                  <label>Context in tokens<input type="number" min="1" bind:value={m.context}/></label>
                  <label>Largest answer in tokens<input type="number" min="1" bind:value={m.output}/></label>
                  {#if !server.free}
                    <label>Input dollars per million<input type="number" step="any" min="0" bind:value={m.input_price}/></label>
                    <label>Output dollars per million<input type="number" step="any" min="0" bind:value={m.output_price}/></label>
                  {/if}
                </div>
                <p>{price(m,server.free)}</p>
                {#if probe}
                  <p>{probe.seconds ? 'Answers in about ' + seconds(probe.seconds) : 'No timed answer'}. Can use a required tool? {result(probe.tools)}. Keeps to a form? {result(probe.schema)}. Reads images? {result(probe.images ?? null)}. Streams replies? {result(probe.stream ?? null)}.</p>
                {:else}<p>Saving tests this model with invented text and a sample image.</p>{/if}
                {#if server.enabled && m.enabled}<Button class="min-h-11" variant="outline" onclick={() => save(id(m))}>Save and test</Button>{/if}
                {@render feedback(id(m))}
                {#if uses([id(m)]).length}<p>Used by {uses([id(m)]).join(', ')}.</p>{/if}
              </div>
            {/each}
          </div>
        {/each}
        <div class="server">
          <h3>Add a server</h3>
          <div class="fields">
            <label>Provider
              <select id="new-provider" value={preset} onchange={(e) => {
                 preset = e.currentTarget.value;
                 name = preset === 'Other' ? '' : preset.toLowerCase().replace('google ', '');
                 address = presets[preset];
              }}>
                {#each Object.keys(presets) as label}<option>{label}</option>{/each}
              </select>
            </label>
            <label>Short name<input bind:value={name}/></label>
            <label>API address<input type="url" bind:value={address}/></label>
            {#if saved.canStoreKeys}
              <label>Key for the new server (optional)<input class="secret" type="text" autocomplete="off" spellcheck="false" bind:value={newKey}/></label>
            {/if}
          </div>
          <p>Use HTTPS or a private network address. For a home server, replace PRIVATE-IP with its address.</p>
          <Button class="min-h-11" variant="outline" disabled={!name || !address || address.includes('PRIVATE-IP')} onclick={addServer}>Add server</Button>
          {@render feedback("add")}
        </div>
      </section>
      <section>
        <h2>Jobs</h2>
        <p>Each group sets a model for its jobs. Open the list to choose a different model for one job. A task or frame can have its own choice.</p>
        <p>For team members, name a server model explicitly. Automatic difficulty choices only rank Claude models.</p>
        <label>Default model
          <select bind:value={draft.default}><option value="">Use existing settings</option>{@render removed(draft.default)}
            {#each regular as target}<option>{target}</option>{/each}
          </select>
        </label>
        {#each groups as group}
          {@const jobs = saved.jobs.filter(j => j.group === group)}
          {@const c = draft.choices[group]}
          <div class="group">
            <div class="fields">
              <label>Model for {group.toLowerCase()}<select bind:value={c.model}>{@render removed(c.model)}
                <option value="">Use defaults</option>{#each regular as target}<option>{target}</option>{/each}
              </select></label>
              <label>If a job fails<select bind:value={c.fallback}>{@render removed(c.fallback)}
                <option value="">Use the default if available</option><option value="stop">Stop</option>
                {#each regular.filter(t => t !== c.model) as target}<option>{target}</option>{/each}
              </select></label>
            </div>
            <details>
              <summary>Choose by job ({jobs.length})</summary>
              {#each jobs as job (job.id)}{@render editor(job)}{/each}
            </details>
          </div>
        {/each}
      </section>
      <section>
        <h2>Memory search</h2>
        {#if saved.search}
          <label class="check"><input type="checkbox" bind:checked={draft.choices.embedding.local_only}/> Keep embeddings at home</label>
          {#if draft.choices.embedding.local_only}
            <p>After saving, only private network addresses can receive questions or stored texts. Cloud rebuilds pause and cloud search falls back to text.</p>
          {/if}
          {#if draft.choices.embedding.local_only !== (saved.profile.choices.embedding?.local_only ?? false)}
            <p>Save models before changing search.</p>
          {:else}
            {#key saved.revision}
              <SearchModel initial={saved.search} servers={saved.profile.servers} revision={saved.revision} legacy={saved.embedding} />
            {/key}
          {/if}
        {:else}
          <p>{saved.textOnly ? 'Text search only.' : saved.embedding + '.'}</p>
        {/if}
      </section>
      <section>
        <h2>Other services</h2>
        <p>Search reranking runs locally. Browser tasks use {saved.browser} through Claude{!saved.claude || !saved.profile.claude ? ' (unavailable)' : ''}. The optional second judge uses {saved.judge}.</p>
      </section>
    </fieldset>
    <section>
      <h2>Recent failures and fallbacks</h2>
      {#each saved.events as event}
        <p>{fmtUtc(event.at)} · {saved.jobs.find(j => j.id === event.purpose)?.label ?? event.purpose} · {event.model}
          {event.reason.toLowerCase()}. {event.fallback ? 'Tried ' + event.fallback + '.' : 'Stopped.'}</p>
      {:else}
        <p>No failures recorded.</p>
      {/each}
    </section>
    {#if dirty || conflicts.length || (place === 'jobs' && (error || message))}
    <div class="actions">
      <!-- In the sticky bar, or a failed save is out of sight from the top of the page. -->
      {#if error || !dirty}{@render feedback('jobs')}{/if}
      {#if conflicts.length}<p class="warn">Choose replacements for {conflicts.map(j => j.label).join(', ')} before saving.</p>{/if}
      {#if dirty}
      <div class="line">
        <Button class="min-h-11" variant="outline" disabled={busy} onclick={() => { if (saved) show($state.snapshot(saved)); message = error = ''; }}>Discard changes</Button>
        <Button class="min-h-11" disabled={busy} onclick={() => save()}>{busy ? 'Working…' : 'Save models'}</Button>
      </div>
      {/if}
    </div>
    {/if}
  {/if}
</div>

<style>
  .models {display:grid; gap:1rem; grid-template-columns:minmax(0,1fr); max-width: 60rem; margin-inline:auto; overflow-wrap:anywhere;}
  section, .actions {padding:1.25rem; background:var(--surface); border:1px solid var(--border); border-radius:var(--card-radius); box-shadow:var(--card-shadow);}
  fieldset {border:none; padding:0; margin:0; min-width:0; display:grid; gap:1rem; grid-template-columns:minmax(0,1fr);}
  h2, h3, label, summary {font-weight:600; color:var(--text);}
  h2 {font-size:1.1rem;}
  p {margin:.35rem 0; font-size:.9rem; line-height:1.55; color:var(--muted);}
  a, summary {cursor:pointer; text-decoration:underline; text-underline-offset:.25em;}
  summary {padding:.75rem 0; list-style:none;}
  details[open] summary {color:var(--accent-text);}
  .server, .group, .job {padding:.9rem 0; border-top:1px solid var(--border); margin-top:.85rem;}
  .group {padding-bottom:0; margin-top:.4rem;}
  .fields, .job {display:grid; gap:.75rem; grid-template-columns:repeat(2,minmax(0,1fr)); margin-block:.75rem;}
  .job {gap:1.5rem;}
  .job .fields {grid-template-columns:minmax(0,1fr); margin:0;}
  .line {display:flex; flex-wrap:wrap; gap:.75rem; align-items:center; margin:.55rem 0;}
  .line h3, .line label:not(.check) {flex:1; min-width:9rem;}
  .model {background:var(--bg); border:1px solid var(--border); border-radius:var(--radius-sm); padding:.9rem; margin:.875rem 0;}
  label {display:grid; gap:.35rem; font-size:.9rem; min-width:0;}
  input:not([type=checkbox]), select {width:100%; min-width:0; min-height:2.75rem; padding:.5rem .625rem; color:var(--text); background:var(--surface); border:1px solid var(--field-border); border-radius:var(--radius-sm); font-weight:400;}
  .check {display:flex; gap:.5rem; align-items:center; min-height:2.75rem;}
  input[type=checkbox] {width:1.125rem; height:1.125rem; flex-shrink:0;}
  .warn {color:var(--text); background:color-mix(in srgb,var(--action) 10%,var(--surface)); padding:.75rem; border-radius:var(--card-radius);}
  .secret {-webkit-text-security:disc;}
  .models a, summary {min-height:2.75rem;}
  .models a {display:inline-flex; align-items:center;}
  .job span {color:var(--muted); font-size:.875rem;}
  .job.compact {align-items:center; margin:0; padding:.5rem 0;}
  .actions {position:sticky; bottom:.75rem; z-index:2; padding:.625rem 1rem; max-height:42vh; overflow:auto;}
  .actions .line {justify-content:flex-end;}
  @media(max-width:650px) {
    section,.actions {padding:.875rem;}
    .fields,.job {grid-template-columns:minmax(0,1fr);}
    .job {gap:.6rem;}
    .line {gap:.5rem;}
    .line label:not(.check) {flex-basis:100%;}
  }
</style>
