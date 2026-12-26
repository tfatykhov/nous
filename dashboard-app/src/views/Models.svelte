<script lang="ts">
  import { onMount } from 'svelte';
  import { Button } from '$lib/ui/button';
  import { readModels, saveModels, discover, presets, empty, id, result, price, seconds,
    type Profile, type Server, type Model, type Answer, type Job } from '$lib/providers';
  import type { ApiAnswerError } from '$lib/api';

  let saved = $state<Answer>();
  let draft = $state<Profile>({ servers: [], models: [], choices: {}, default: '', claude: true });
  let keys = $state<Record<string,string>>({});
  let listed = $state<Record<string,Model[]>>({});
  let busy = $state(false);
  let error = $state('');
  let message = $state('');
  let preset = $state('OpenAI');
  let name = $state('openai');
  let address = $state(presets.OpenAI);
  let typed = $state<Record<string,string>>({});
  const groups = $derived([...new Set(saved?.jobs.map(j => j.group))]);
  const liveClaude = $derived(draft.claude && saved?.claude ? saved.claudeModels.filter(m => m.startsWith('claude-') && !m.includes('/')) : []);
  const enabled = $derived([...liveClaude, ...draft.models.filter(m => m.enabled && draft.servers.some(s => s.name === m.server && s.enabled)).map(id)]);
  const forbidden = 'Open through the login proxy with owner access to read and change saved models.';
  const destination = (model: string) => draft.servers.find(s => model.startsWith(s.name + '/'))?.address ?? (model === 'auto' ? 'Automatic choice' : 'Anthropic');
  const uses = (targets: string[]) => saved?.jobs.filter(j => targets.includes(j.model) || targets.includes(j.backup ?? '')).map(j => j.label) ?? [];
  const conflicts = $derived(saved?.jobs.filter(j => {
    const own = draft.choices[j.id];
    const group = draft.choices[j.group];
    const model = own.model || (!j.needsClaude && (group.model || draft.default)) || j.model;
    const backup = own.fallback || group.fallback;
    return (j.available && model !== 'auto' && !enabled.includes(model)) ||
      (!j.needsClaude && backup && backup !== 'stop' && !enabled.includes(backup));
  }) ?? []);

  function show(data: Answer) {
    const profile = structuredClone(data.profile);
    for (const job of data.jobs) {
      profile.choices[job.group] ??= empty();
      profile.choices[job.id] ??= empty();
    }
    draft = profile;
    saved = data;
    keys = {};
  }

  async function run(action: () => Promise<void>) {
    busy = true;
    message = error = '';
    try { await action(); }
    catch (e) {
      const err = e as ApiAnswerError;
      error = err.status === 403 ? forbidden : (err.body as {error?: string})?.error ?? 'Could not reach Nous. Try again.';
    } finally { busy = false; }
  }
  onMount(() => { void run(async () => show(await readModels())); });

  function save(test?: string) {
    if (!saved || busy) return;
    const revision = saved.revision;
    void run(async () => {
      show(await saveModels(revision, draft, keys, test));
      message = test ? 'Test finished. Review the results below.' : 'Saved. The next call uses these choices.';
    });
  }

  function addServer() {
    const key = name.trim();
    if (key === 'claude' || !/^[a-z][a-z0-9_-]{0,30}$/.test(key) || draft.servers.some(s => s.name === key)) {
      error = 'Use a new short name starting with a lowercase letter.'; return;
    }
    draft.servers.push({ name: key, address: address.trim(), enabled: true, free: false });
    name = address = '';
    message = 'Save to list models or enter a model name below.';
  }
  function loadModels(s: Server) {
    void run(async () => {
      listed[s.name] = (await discover(s.name)).models;
      if (!listed[s.name].length) message = 'No models listed. Enter the model name below.';
    });
  }
  function addModel(server: string, model?: Model) {
    const value = model ?? { server, name: typed[server]?.trim(), context: null, output: null, input_price: null, output_price: null, enabled: true };
    if (!value.name || draft.models.some(m => id(m) === id(value))) return;
    draft.models.push({ ...value }); typed[server] = '';
  }
  function removeServer(name: string) {
    draft.models = draft.models.filter(m => m.server !== name);
    draft.servers = draft.servers.filter(s => s.name !== name);
    delete keys[name]; delete listed[name];
  }
  function backups(job: Job, current: string, limit: number | null) {
    return enabled.filter(target => target !== current && (!limit ||
      (saved?.probes[current]?.seconds ?? 0) + (saved?.probes[target]?.seconds ?? 0) < limit));
  }
</script>

{#snippet editor(job: Job)}
  {@const c = draft.choices[job.id]}
  {@const current = c.model || (!job.needsClaude && draft.choices[job.group].model) || job.model}
  {@const limit = c.timeout || job.limit}
  {@const speed = saved?.probes[current]?.seconds}
  {@const model = draft.models.find(m => id(m) === current)}
  <div class="job">
    <div>
      <h3>{job.label}</h3>
      <p>Now using {job.model} {job.available ? 'at ' + destination(job.model) : '(unavailable)'}</p>
      {#if job.backup}<p>On failure, {job.backup} at {destination(job.backup)}</p>{/if}
      <p>{job.needsClaude ? 'This job still needs Claude for tools, streaming or files.' : job.effect}</p>
      {#if job.group === 'Checks'}<p>A weaker model can miss a risk or make the wrong call.</p>{/if}
      {#if ['outcome_detector','sleep_contradiction','outside_judge','brief_judge'].includes(job.id)}
        <p>A model that reviews its own work may repeat the same mistake.</p>
      {/if}
      {#if job.counts.failures}
        <p class="warn">Last day. {job.counts.failures} failures, {job.counts.timeouts} timeouts, {job.counts.fallbacks} fallbacks.</p>
      {/if}
    </div>
    <div class="fields">
      <label>Model for {job.label}
        <select bind:value={c.model}>
          <option value="">Use the usual choice</option>
          {#each job.needsClaude ? liveClaude : enabled as target}<option>{target}</option>{/each}
        </select>
      </label>
      {#if !job.needsClaude}
        <label>If this fails
          <select bind:value={c.fallback}>
            <option value="">Use the default if available</option><option value="stop">Stop</option>
            {#each backups(job,current,limit) as target}<option>{target}</option>{/each}
          </select>
        </label>
        <label class="check"><input type="checkbox" bind:checked={c.local_only}/> Keep this job at home even on failure</label>
        {#if job.adjustable}
          <label>Time limit in seconds<input type="number" min="0.01" max="600" step="any" placeholder={String(job.limit)} bind:value={c.timeout}/></label>
        {/if}
        {#if limit && !speed && !job.adjustable}<p>This job waits {seconds(limit)}.</p>{/if}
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
  <a href="#/settings">Settings</a>
  <h1 class="page-h1">Models</h1>
  <p>Choose where Nous sends text. Jobs can include your profile, chat, memories, email and information remembered from mail.</p>
  {#if !saved}
    {#if error}
      <section><h2>Owner access needed</h2><p role="status">{error}</p>
        <p>Set the owner secret digest on the server and have your login proxy send the matching secret. You can also choose a server and model in the environment before first start.</p>
      </section>
    {:else}<p role="status">Reading models…</p>{/if}
  {:else}
    {#if saved.ignored}<p class="warn">The saved choice takes priority over the different environment setting.</p>{/if}
    {#if saved.missing.length}
      <section><h2>Saved choices that cannot run</h2>
        {#each saved.missing as missing}<p>{missing}</p>{/each}
      </section>
    {/if}
    <fieldset disabled={busy}>
      <section>
        <h2>Servers and models</h2>
        {#if !saved.canStoreKeys}<p>To save a key here, mount the host credential file and set NOUS_MCP_CLIENT_KEY_FILE. Servers without keys work now.</p>{/if}
        <div class="server">
          <label class="check"><input type="checkbox" bind:checked={draft.claude} disabled={!saved.claude}/> Claude</label>
          <p>{saved.claude ? 'Uses your existing Anthropic sign-in.' : 'Set Anthropic credentials on the server to use Claude. Chat and tool jobs still need Claude.'}</p>
        </div>
        {#each draft.servers as server (server.name)}
          {@const original = saved.profile.servers.find(s => s.name === server.name)}
          {@const models = draft.models.filter(m => m.server === server.name)}
          <div class="server">
            <div class="line"><h3>{server.name}</h3>
              <label class="check"><input type="checkbox" bind:checked={server.enabled}/> Enabled</label>
              <Button variant="outline" onclick={() => removeServer(server.name)}>Remove server</Button>
            </div>
            <div class="fields">
              <label>Server address<input type="url" bind:value={server.address}/></label>
              {#if saved.canStoreKeys}
                <label>{saved.keys.includes(server.name) ? 'Replace key' : 'Optional key'}
                  <input type="password" autocomplete="new-password" value={keys[server.name] ?? ''}
                    oninput={(e) => { if (e.currentTarget.value) keys[server.name] = e.currentTarget.value; else delete keys[server.name]; }}/>
                </label>
              {/if}
              {#if saved.keys.includes(server.name)}
                <p>Key saved. Changing the address clears it.</p>
                <Button variant="outline" onclick={() => keys[server.name] = ''}>{keys[server.name] === '' ? 'Key will be removed' : 'Remove key'}</Button>
              {/if}
              <label class="check"><input type="checkbox" bind:checked={server.free}/> Runs at home and is free</label>
            </div>
            {#if original?.address === server.address && original.enabled && server.enabled}
              <Button variant="outline" onclick={() => loadModels(server)}>List models</Button>
              {#each listed[server.name] ?? [] as offered}
                <label class="check"><input type="checkbox" checked={models.some(m => m.name === offered.name)}
                  onchange={(e) => { if (e.currentTarget.checked) addModel(server.name, offered); else draft.models = draft.models.filter(m => id(m) !== id(offered)); }}/> {offered.name}</label>
              {/each}
            {/if}
            <div class="line">
              <label>Model name<input bind:value={typed[server.name]} /></label>
              <Button variant="outline" onclick={() => addModel(server.name)}>Add model</Button>
            </div>
            {#each models as m (m.name)}
              {@const probe = saved.probes[id(m)]}
              <div class="model">
                <div class="line"><h3>{m.name}</h3>
                  <label class="check"><input type="checkbox" bind:checked={m.enabled}/> Enabled</label>
                  <Button variant="outline" onclick={() => draft.models = draft.models.filter(row => row !== m)}>Remove model</Button>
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
                  <p>{probe.seconds ? 'Answers in about ' + seconds(probe.seconds) : 'No timed answer'}. Can use a required tool? {result(probe.tools)}. Keeps to a form? {result(probe.schema)}.</p>
                {:else}<p>Saving tests this model with invented text.</p>{/if}
                {#if server.enabled && m.enabled}<Button variant="outline" onclick={() => save(id(m))}>Save and test</Button>{/if}
                {#if uses([id(m)]).length}<p>Used by {uses([id(m)]).join(', ')}.</p>{/if}
              </div>
            {/each}
          </div>
        {/each}
        <div class="server">
          <h3>Add a server</h3>
          <div class="fields">
            <label>Provider
              <select value={preset} onchange={(e) => {
                 preset = e.currentTarget.value;
                 name = preset === 'Other' ? '' : preset.toLowerCase().replace('google ', '');
                 address = presets[preset];
              }}>
                {#each Object.keys(presets) as label}<option>{label}</option>{/each}
              </select>
            </label>
            <label>Short name<input bind:value={name}/></label>
            <label>API address<input type="url" bind:value={address}/></label>
          </div>
          <p>Use HTTPS or a private network address. For a home server, replace PRIVATE-IP with its address.</p>
          <Button variant="outline" disabled={!name || !address || address.includes('PRIVATE-IP')} onclick={addServer}>Add server</Button>
        </div>
      </section>
      <section>
        <h2>Jobs</h2>
        <p>Each group sets a model for its text jobs. Open the list to choose a different model for one job. A task or frame can have its own choice.</p>
        <label>Default text model
          <select bind:value={draft.default}><option value="">Use existing settings</option>
            {#each enabled as target}<option>{target}</option>{/each}
          </select>
        </label>
        {#each groups as group}
          {@const jobs = saved.jobs.filter(j => j.group === group)}
          {@const c = draft.choices[group]}
          <div class="group">
            <div class="fields">
              <label>{group}<select bind:value={c.model}>
                <option value="">Use defaults</option>{#each enabled as target}<option>{target}</option>{/each}
              </select></label>
              <label>If a text job fails<select bind:value={c.fallback}>
                <option value="">Use the default if available</option><option value="stop">Stop</option>
                {#each enabled.filter(t => t !== c.model) as target}<option>{target}</option>{/each}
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
        <h2>Other services</h2>
        <p>Memory search. {saved.textOnly ? 'Text search only. No embedding key is configured.' : saved.embedding}
          Changing embedding models needs a rebuild of every stored vector. This choice is locked for now.</p>
        <p>Search reranking runs locally. Browser tasks use {saved.browser} through Claude{!saved.claude || !saved.profile.claude ? ' (unavailable)' : ''}. The optional second judge uses {saved.judge}.</p>
      </section>
    </fieldset>
    <section>
      <h2>Recent failures and fallbacks</h2>
      {#each saved.events as event}
        <p>{new Date(event.at).toLocaleString()} · {saved.jobs.find(j => j.id === event.purpose)?.label ?? event.purpose} · {event.model}
          {event.reason.toLowerCase()}. {event.fallback ? 'Tried ' + event.fallback + '.' : 'Stopped.'}</p>
      {:else}
        <p>No failures recorded.</p>
      {/each}
    </section>
    <div class="actions">
      {#if conflicts.length}<p class="warn">Choose replacements for {conflicts.map(j => j.label).join(', ')} before saving.</p>{/if}
      {#if error}<p class="warn" role="alert">{error}</p>
      {:else if message}<p role="status">{message}</p>{/if}
      <div class="line">
        <Button variant="outline" disabled={busy} onclick={() => { if (saved) show($state.snapshot(saved)); message = error = ''; }}>Discard changes</Button>
        <Button disabled={busy} onclick={() => save()}>{busy ? 'Working…' : 'Save models'}</Button>
      </div>
    </div>
  {/if}
</div>

<style>
  .models {display:grid; gap:1rem; grid-template-columns:minmax(0,1fr); max-width: 60rem; margin-inline:auto; overflow-wrap:anywhere;}
  section, .actions {padding:1.25rem; background:var(--surface); border:1px solid var(--border); border-radius:1rem; box-shadow:var(--card-shadow);}
  fieldset {border:none; padding:0; margin:0; min-width:0; display:grid; gap:1rem; grid-template-columns:minmax(0,1fr);}
  h2, h3, label, summary {font-weight:600; color:var(--text);}
  h2 {font-size:1.1rem;}
  p {margin:.35rem 0; font-size:.9rem; line-height:1.55; color:var(--muted);}
  a, summary {cursor:pointer; text-decoration:underline; text-underline-offset:.25em;}
  summary {padding:.75rem 0; list-style:none;}
  details[open] summary {color:var(--accent);}
  .server, .group, .job {padding:.9rem 0; border-top:1px solid var(--border); margin-top:.85rem;}
  .group {padding-bottom:0; margin-top:.4rem;}
  .fields, .job {display:grid; gap:.75rem; grid-template-columns:repeat(2,minmax(0,1fr)); margin-block:.75rem;}
  .job {gap:1.5rem;}
  .job .fields {grid-template-columns:minmax(0,1fr); margin:0;}
  .line {display:flex; flex-wrap:wrap; gap:.75rem; align-items:center; margin:.55rem 0;}
  .line h3, .line label:not(.check) {flex:1; min-width:9rem;}
  .model {background:var(--bg); border:1px solid var(--border); border-radius:.75rem; padding:.9rem; margin:.875rem 0;}
  label {display:grid; gap:.35rem; font-size:.9rem; min-width:0;}
  input:not([type=checkbox]), select {width:100%; min-width:0; min-height:2.75rem; padding:.5rem .625rem; color:var(--text); background:var(--surface); border:1px solid var(--border); border-radius:.5rem; font-weight:400;}
  .check {display:flex; gap:.5rem; align-items:center; min-height:2.75rem;}
  input[type=checkbox] {width:1.125rem; height:1.125rem; flex-shrink:0; accent-color:var(--accent);}
  .warn {color:var(--text); border-left:3px solid var(--accent); padding-left:.75rem;}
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
