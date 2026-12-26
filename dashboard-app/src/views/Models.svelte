<script lang="ts">
  import { routeHref } from '$lib/router';
  import { onMount, tick } from 'svelte';
  import { fmtUtc } from '$lib/harness';
  import { Button } from '$lib/ui/button';
  import { readModels, saveModels, discover, managePlan, permissions, presets, empty, id, result, price, seconds,
    type Profile, type Server, type Model, type Answer, type Job } from '$lib/providers';
  import { apiRequest, type ApiAnswerError } from '$lib/api';
  import ChatGPT from './ChatGPT.svelte';
  import SearchModel from './SearchModel.svelte';

  let { setup = false }: { setup?: boolean } = $props();
  let saved = $state<Answer>();
  let draft = $state<Profile>({ servers: [], models: [], choices: {}, default: '', claude: true, chatgpt: true });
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
  let adding = $state(false);
  let opened = $state<Record<string, boolean>>({});
  let planBusy = $state(false);
  const active = $derived(saved?.plan?.accounts.find(a => a.id === saved?.plan?.active));
  const connected = $derived(!!saved?.plan?.accounts.length);
  const claude = $derived(saved?.claudeModels.filter(m => m.startsWith('claude-') && !m.includes('/')) ?? []);
  const planModels = $derived(saved?.plan?.models?.map(model => 'ChatGPT/' + model.slug) ?? []);
  const catalog = $derived([
    { name: 'Claude', models: saved?.claude && draft.claude ? claude : [] },
    { name: 'ChatGPT plan', models: connected && draft.chatgpt ? planModels : [] },
    ...draft.servers.map(s => ({ name: s.name, models: s.enabled ? draft.models.filter(m => m.enabled && m.server === s.name).map(id) : [] })),
  ]);
  const enabled = $derived(catalog.flatMap(p => p.models));
  const setupTarget = $derived(saved?.profile.default || saved?.jobs.find(j => j.id === 'chat')?.model || '');
  const planStatus = $derived(!active ? 'Choose an account' : ({
    ready: 'Signed in, plan usage', paused: 'Plan paused', limited: 'No plan access',
    ineligible: 'Plan unavailable', offline: 'Signed out',
  })[active.status]);
  const forbidden = 'Open through the login proxy with owner access to read and change saved models.';
  const isPlan = (model: string) => model.startsWith('ChatGPT/');
  const title = (model: string) => isPlan(model) ? 'ChatGPT plan / ' +
    (saved?.plan?.models?.find(m => 'ChatGPT/' + m.slug === model)?.name ?? model.slice(8)) : model;
  const destination = (model: string) => isPlan(model) ? 'OpenAI via your ChatGPT plan' : draft.servers.find(s => model.startsWith(s.name + '/'))?.address ?? (model === 'auto' ? 'Automatic choice' : 'Anthropic');
  const sourceName = (key: string) => key === 'default' ? 'Default model' : key === 'standard' ? 'Standard' : saved?.jobs.find(j => j.id === key)?.label ?? key;

  function staysHome(job: Job): boolean {
    const own = draft.choices[job.id];
    const group = draft.choices[job.group];
    if (own.local_only || group.local_only) return true;
    if (!job.inherits || own.model || (group.model && !reason(job, group.model, false))) return false;
    const parent = saved?.jobs.find(j => j.id === job.inherits);
    return !!parent && staysHome(parent);
  }

  function reason(job: Job, model: string, home = staysHome(job)) {
    if (isPlan(model) && job.planGroup === null) return 'cannot use ChatGPT';
    if (home) {
      const server = model.split('/')[0];
      if (!saved?.homeServers?.includes(server) || draft.servers.find(s => s.name === server)?.address !==
          saved.profile.servers.find(s => s.name === server)?.address) return 'must stay at home';
    }
    for (const feature of job.requires ?? []) {
      if (saved?.probes[model]?.[feature] === false)
        return { tools: 'needs tool support', schema: 'needs structured answers', images: 'needs image support' }[feature];
    }
    return '';
  }

  function withinLimit(job: Job, first: string, second: string) {
    const limit = draft.choices[job.id].timeout || job.limit;
    return !limit || (saved?.probes[first]?.seconds ?? 0) + (saved?.probes[second]?.seconds ?? 0) < limit;
  }

  function preview(job: Job) {
    const own = draft.choices[job.id];
    const group = draft.choices[job.group];
    const skipped: {key: string; why: string; backup?: boolean}[] = [];
    let usual = job.standard ?? job.model;
    let source = 'standard';
    for (const key of (job.sources ?? [job.id, job.group, 'default']).slice(1)) {
      const candidate = key === 'default' ? draft.default : draft.choices[key]?.model;
      if (!candidate) continue;
      const why = reason(job, candidate);
      if (why) {
        if (!own.model) skipped.push({key, why});
        continue;
      }
      usual = candidate;
      source = key;
      break;
    }
    const model = own.model || usual;
    let backup = group.fallback;
    if (backup && backup !== 'stop' && reason(job, backup)) {
      if (!own.fallback) skipped.push({key: job.group, why: reason(job, backup), backup: true});
      backup = '';
    }
    const explicit = !!backup;
    let noBackup = '';
    if (!backup) {
      if (job.explicitBackup) noBackup = 'Private checks need a backup chosen here or for the group.';
      else if (isPlan(model)) noBackup = 'ChatGPT needs an explicit backup.';
      else if (model.includes('/')) {
        const candidates = [draft.default, draft.choices.Conversation?.model, saved?.standard];
        backup = candidates.find(t => t && !isPlan(t) && !reason(job, t)) ?? '';
        if (!backup && staysHome(job)) noBackup = 'This job must stay at home.';
        else if (!backup && candidates.some(t => t && isPlan(t))) noBackup = 'ChatGPT never runs as an automatic backup.';
      }
    }
    if (backup === 'stop') noBackup = 'The group stops on failure.';
    else if (backup === model) noBackup = 'The backup is the same model.';
    else if (backup && !withinLimit(job, model, backup)) noBackup = 'Both calls would exceed the time limit.';
    else if (backup && !explicit && !enabled.includes(backup)) noBackup = 'The backup model is unavailable.';
    if (noBackup) backup = '';
    return {job, model, usual, source, skipped, backup, noBackup, second: own.fallback || backup,
      primaryKey: own.model ? job.id : source, backupKey: own.fallback ? job.id : explicit ? job.group : ''};
  }
  const routes = $derived(saved?.jobs.map(preview) ?? []);
  function uses(targets: string[], includeSaved = false) {
    return routes.filter(r => targets.includes(r.model) || targets.includes(r.second) ||
      (includeSaved && (targets.includes(r.job.model) || targets.includes(r.job.backup ?? ''))))
      .map(r => r.job.label);
  }
  const conflicts = $derived(routes.filter(({job, model, second}) =>
    (job.available && model !== 'auto' && !enabled.includes(model)) ||
    (second && second !== 'stop' && !enabled.includes(second))).map(r => r.job.label));
  function showJob(id: string) {
    const menu = document.getElementById('job-' + id);
    const group = menu?.closest('details');
    if (group) group.open = true;
    menu?.focus();
  }
  function usualModels(jobs: Job[]) {
    const models = [...new Set(jobs.map(j => title(j.standard ?? j.model)))];
    return 'Standard: ' + models.join(', ');
  }
  const workers = $derived(routes.filter(r => r.job.id !== 'subtask' && r.job.sources?.includes('subtask')).map(r => r.job.label));
  function needs(key: string, group: string) {
    return routes.filter(r => (r.job.planGroups ?? [r.job.planGroup]).includes(group) &&
      ((r.primaryKey === key && isPlan(r.model)) || (r.backupKey === key && isPlan(r.second)))).map(r => r.job);
  }
  function allow(group: string, where: string) {
    const revision = saved?.plan?.revision;
    const account = active?.id;
    if (!account || revision == null || planBusy) return;
    void run(where, async () => {
      const answer = await managePlan(revision, account, 'consent', { group, allow: true });
      if (saved) saved.plan = answer.plan;
      message = answer.warning;
    });
  }
  function toggleAdd() {
    adding = !adding;
    if (adding) void tick().then(() => document.getElementById('new-provider')?.focus());
  }
  function toggle(key: string) {
    opened[key] = !opened[key];
  }

  const levels: Record<string,string> = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max' };
  function effortNote(target: string, choice: string, job?: Job, backup = false) {
    const subject = backup ? 'Backup' : 'This model';
    if (target === 'auto') return 'Effort depends on the model chosen for this job.';
    const options = saved?.efforts?.[target];
    const server = target.split('/')[0];
    if (!options || draft.servers.find(s => s.name === server)?.address !== saved?.profile.servers.find(s => s.name === server)?.address)
      return 'Save this model to see its effort.';
    const key = choice || job?.effortSource || 'simple';
    const sent = options[key];
    const describe = (value: string | null) => value === 'none' ? 'Reasoning off' : levels[value ?? ''] || 'Model’s own default';
    if (job?.needsTools && options.tools && options.tools[key] !== sent)
      return 'With tools, ' + describe(options.tools[key]) + '. Without tools, ' + describe(sent) + '.';
    if (!sent) return choice ? subject + ' decides itself.' : backup ? 'Backup uses its own default.' : 'Model’s own default.';
    if (sent === 'none') return backup ? 'Backup reasoning off.' : 'Reasoning off.';
    return (backup ? 'Backup uses ' : 'Uses ') + levels[sent] + '.';
  }

  function normalize(data: Answer) {
    const profile = $state.snapshot(data.profile);
    profile.chatgpt ??= true;
    profile.effort ??= '';
    for (const job of data.jobs) {
      profile.choices[job.group] ??= empty();
      profile.choices[job.id] ??= empty();
      profile.choices[job.id].effort ??= '';
    }
    if (data.search) profile.choices.embedding ??= empty();
    return profile;
  }

  function show(data: Answer) {
    draft = normalize(data);
    baseline = JSON.stringify(draft);
    saved = data;
    if (active?.welcome || active?.status === 'paused') opened.ChatGPT = true;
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
      opened[key] = true;
      place = key;
      await list(key);
      await tick();
      document.getElementById('details-' + key)?.scrollIntoView?.({block:'nearest'});
    });
  }

  async function list(server: string) {
    listed[server] = (await discover(server)).models;
    for (const offered of listed[server]) {
      const existing = draft.models.find(m => id(m) === id(offered));
      if (existing && !existing.context && offered.context) existing.context = offered.context;
    }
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
    void tick().then(() => document.getElementById('add-provider')?.focus({preventScroll:true}));
  }
</script>

{#snippet feedback(at: string)}
  {#if place === at}
    {#if error}<p class="warn" role="alert" tabindex="-1" id="models-feedback">{error}</p>
    {:else if message}<p role="status" tabindex="-1" id="models-feedback">{message}</p>{/if}
  {/if}
{/snippet}

{#snippet options(value: string, first: string, job?: Job, primary?: string)}
  <option value="">{first}</option>
  {#if primary !== undefined}<option value="stop">Stop</option>{/if}
  {#if value && value !== 'stop' && !enabled.includes(value)}
    <option disabled value={value}>Removed: {value}. Choose another</option>
  {/if}
  {#each catalog as provider}
    {#if provider.models.length}
      <optgroup label={provider.name}>
        {#each provider.models as target}
          {@const why = job && reason(job, target, primary === undefined
            ? draft.choices[job.id].local_only || draft.choices[job.group].local_only : staysHome(job))}
          {#if target !== primary && (!job || !primary || withinLimit(job, primary, target))}
            <option disabled={!!why} value={target}>{title(target)}{why ? ' (' + why + ')' : ''}</option>
          {/if}
        {/each}
      </optgroup>
    {/if}
  {/each}
{/snippet}

{#snippet consent(key: string)}
  {#if active && draft.chatgpt}
    {#each permissions as [group, , action]}
      {@const jobs = needs(key, group)}
      {#if jobs.length && !active.grants.includes(group)}
        <div class="grant">
          <label class="check"><input type="checkbox" disabled={planBusy || active.status !== 'ready'}
            onchange={e => { e.currentTarget.checked = false; allow(group, 'permission-' + key); }}/>
            Let ChatGPT {action}
          </label>
          <p>Needed for {jobs.map(j => j.label).join(', ')}. This immediately lets the account send this work to OpenAI and use plan limits or credits.</p>
          {#if group === 'checks' && jobs.some(j => j.id === 'subtask')}<p>Companion actions use the worker model with Background checks permission.</p>{/if}
          {#if active.status !== 'ready'}<p>Open the ChatGPT plan provider to restore access first.</p>{/if}
        </div>
      {/if}
    {/each}
    {@render feedback('permission-' + key)}
  {/if}
{/snippet}

{#snippet row(key: string, label: string, status: string, targets: string[], on: boolean, change: (value: boolean) => void)}
  <div class="provider">
    <h3>{label}</h3>
    <span>{status}</span>
    <span>{targets.length} {targets.length === 1 ? 'model' : 'models'}</span>
    <label class="check"><input type="checkbox" checked={on} aria-label={'Enable ' + label}
      onchange={e => change(e.currentTarget.checked)} />{on ? 'On' : 'Off'}</label>
    <Button class="min-h-11 max-[651px]:col-start-3 max-[651px]:row-[1/4]" variant="outline" aria-label={(opened[key] ? 'Close ' : 'Open ') + label}
      aria-expanded={!!opened[key]} aria-controls={'details-' + key} onclick={() => toggle(key)}>{opened[key] ? 'Close' : 'Open'}</Button>
  </div>
  {#if !on && uses(targets, true).length}<p class="warn">Turning off {label} affects {uses(targets, true).join(', ')}.</p>{/if}
{/snippet}

{#snippet chatDetails()}
  {#if saved?.plan}
    <ChatGPT plan={saved.plan} bind:busy={planBusy} changed={plan => {
      if (!saved) return;
      if (!connected && plan.accounts.length) {
        adding = false;
        opened.ChatGPT = true;
        preset = 'OpenAI';
      }
      saved.plan = plan;
    }}/>
  {/if}
{/snippet}

{#snippet effortOptions(first: string)}
  <option value="">{first}</option>
  {#each Object.entries(levels) as [value, label]}<option {value}>{label}</option>{/each}
{/snippet}

{#snippet editor(route: ReturnType<typeof preview>)}
  {@const job = route.job}
  {@const c = draft.choices[job.id]}
  {@const current = route.model}
  {@const effort = c.effort || draft.effort || ''}
  {@const limit = c.timeout || job.limit}
  {@const speed = saved?.probes[current]?.seconds}
  {@const model = draft.models.find(m => id(m) === current)}
  {@const resting = !enabled.length && current.startsWith('claude-')}
  {@const missing = !resting && current !== 'auto' && !enabled.includes(current)}
  {@const detail = !resting && !missing && (job.needsTools || job.id === 'file_analysis' || c.model || c.fallback || c.local_only || c.timeout || job.counts.failures || job.counts.trimmed ||
    (model && limit && (!speed || speed >= limit)))}
  <div class="job" class:compact={!detail}>
    <div>
      <h3>{job.label}</h3>
      {#if job.id === 'chat'}<p>Only your conversations use this choice.</p>{/if}
      {#if job.id === 'team_lead'}<p>New team sessions use this model. Running sessions keep their model.</p>{/if}
      {#if job.id === 'subtask'}<p>Background jobs such as memory extraction and follow-ups use the worker model when they have no more specific choice. Automatic selection by difficulty chooses among Claude models only.</p>
        {#if workers.length}<details><summary>Which jobs follow workers?</summary><p>{workers.join(', ')}.</p></details>{/if}
      {/if}
      <span>{title(current)}{!c.model ? ' from ' + sourceName(route.source) : ''}{resting ? ' (paused)' : ''}</span>
      {#if missing}<p class="warn">{title(current)} is unavailable. Enable its provider or choose another model.</p>{/if}
      {#each route.skipped as skip}
        <p>This job {skip.why}. It skips the {skip.backup ? 'backup' : 'model'} from {sourceName(skip.key)}.</p>
      {/each}
      {#if c.model && reason(job, c.model)}<p class="warn">Choose another model. This job {reason(job, c.model)}.</p>{/if}
      {#if c.fallback && reason(job, c.fallback)}<p class="warn">Choose another backup. This job {reason(job, c.fallback)}.</p>{/if}
      {#each job.requires ?? [] as ability}
        {#each [current, route.second] as target}
          {#if draft.models.some(m => id(m) === target) && saved?.probes[target]?.[ability] == null}
            <p>{target} has not been tested for {ability === 'tools' ? 'tool calls' : ability === 'images' ? 'images' : 'structured answers'}.</p>
          {/if}
        {/each}
      {/each}
      {#if detail}
      {#if route.second && enabled.includes(route.second)}<p>On failure, {title(route.second)} at {destination(route.second)}</p>{/if}
      <p>{job.effect}</p>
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
      <div class="pair">
        <label>Model
          <select id={'job-' + job.id} aria-label={'Model for ' + job.label} bind:value={c.model}>
            {@render options(c.model, sourceName(route.source) + ': ' + title(route.usual), job)}
          </select>
        </label>
        <label>Effort
          <select aria-label={'Effort for ' + job.label} bind:value={c.effort}>
            {@render effortOptions('Same as default')}
          </select>
        </label>
      </div>
      <div class="effort" aria-live="polite">
        {effortNote(current, effort, job)}
        {#if route.second && route.second !== 'stop'}
          <span>{effortNote(route.second, effort, job, true)}</span>
        {/if}
      </div>
      <label>If this fails
        <select aria-label={'If this fails for ' + job.label} bind:value={c.fallback}>
          {@render options(c.fallback, route.backup ? 'Use ' + title(route.backup) : 'No backup available', job, current)}
        </select>
      </label>
      {#if !c.fallback && route.noBackup}<p>No automatic backup. {route.noBackup}</p>{/if}
      {@render consent(job.id)}
      {#if job.inherits && !c.local_only && !draft.choices[job.group].local_only && staysHome(job)}
        <p>Kept at home by {sourceName(job.inherits)}.</p>
      {/if}
      <label class="check"><input type="checkbox" bind:checked={c.local_only}/> Keep this job at home even on failure</label>
      {#if c.local_only && job.id === 'chat'}
        <p class="warn">This covers the replies only. Reflection, Compaction and Workflow summary can still send the conversation elsewhere. Choose a home model and turn on this switch for each job. Check memory jobs and checks too.</p>
        <div class="line">
          {#each routes.filter(r => ['reflection', 'compaction', 'dag_summary'].includes(r.job.id)) as other}
            <Button variant="outline" class="min-h-11" onclick={() => showJob(other.job.id)}>Set {other.job.label}</Button>
          {/each}
        </div>
      {/if}
      {#if detail}
        {#if c.local_only && !model}<p class="warn">Choose a home model to keep this job at home.</p>{/if}
        {#if c.local_only && job.id === 'subtask'}<p class="warn">This covers the replies only. Memory jobs and checks read the same text with their own models. Choose home models for them too to keep all of it at home.</p>{/if}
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
          {#if model && !model.context}<p>Context size unknown. Long requests may fail.</p>
          {:else if model?.context && model.context < 8192}<p class="warn">This model may not fit long requests.</p>{/if}
          {#if limit && speed && speed >= limit}<p>No time remains for a second model.</p>{/if}
        {/if}
      {/if}
    </div>
  </div>
{/snippet}

<div class="models">
  {#if setup}
    <p>Add a provider and save a tested default model, or choose ChatGPT for your chat. Search can wait until later.</p>
    {#if saved?.profile.default && saved.probes[saved.profile.default]?.seconds}
      <p>{saved.profile.default} passed its test. Finish setup to start chat and background work.</p>
      <Button class="min-h-11" disabled={busy || dirty} onclick={() => run('jobs', async () => {
        await apiRequest('/owner/finish', 'POST');
        location.reload();
      })}>{busy ? 'Working…' : 'Finish setup'}</Button>
    {:else if isPlan(setupTarget)}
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
  <p>Choose which providers receive your requests and files. Jobs can include your profile, chat, memories, email and information remembered from mail.</p>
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
    <fieldset disabled={busy || planBusy}>
      <section>
        <div class="line">
          <h2>Providers</h2>
          <Button id="add-provider" class="min-h-11" aria-expanded={adding} onclick={toggleAdd}>{adding ? 'Close provider list' : 'Add a provider'}</Button>
        </div>
        {#if !connected && (!saved.claude || draft.claude === null) && !draft.servers.length && !adding}
          <p>Add a provider to choose models for chat and other jobs.</p>
        {/if}
        <div hidden={!adding} class="server">
          {#if !saved.canStoreKeys}<p>To save a key here, mount the host credential file and set NOUS_MCP_CLIENT_KEY_FILE. Servers without keys work now.</p>{/if}
          <div class="fields">
            <label>Provider
              <select id="new-provider" value={preset} onchange={(e) => {
                 preset = e.currentTarget.value;
                 newKey = '';
                 if (preset === 'Claude' || preset === 'ChatGPT plan') return;
                 name = preset === 'Other' ? '' : preset.toLowerCase().replace('google ', '');
                 address = presets[preset];
              }}>
                {#if !saved.claude || draft.claude === null}<option>Claude</option>{/if}
                {#if !connected && saved.plan}<option>ChatGPT plan</option>{/if}
                {#each Object.keys(presets) as label}<option>{label}</option>{/each}
              </select>
            </label>
            {#if preset === 'Claude'}
              {#if saved.claude}
                <Button class="min-h-11" onclick={() => {draft.claude = true; opened.Claude = true; adding = false; preset = 'OpenAI';}}>Use existing sign-in</Button>
              {:else}
                <p>Set the Anthropic credentials on the server, restart Nous and reload this page to use Claude.</p>
              {/if}
            {:else if preset !== 'ChatGPT plan'}
            <label>Short name<input bind:value={name}/></label>
            <label>API address<input type="url" bind:value={address}/></label>
            {#if saved.canStoreKeys}
              <label>Key for the new server (optional)<input class="secret" type="text" autocomplete="off" spellcheck="false" bind:value={newKey}/></label>
            {/if}
            {/if}
          </div>
          {#if preset === 'ChatGPT plan' && !connected}
            {@render chatDetails()}
          {:else if preset !== 'Claude'}
          <p>Use HTTPS or a private network address. For a home server, replace PRIVATE-IP with its address.</p>
          <Button class="min-h-11" variant="outline" disabled={!name || !address || address.includes('PRIVATE-IP')} onclick={addServer}>Add server</Button>
          {@render feedback("add")}
          {/if}
        </div>
        {#if saved.claude && draft.claude !== null}
          {@render row('Claude', 'Claude', 'Signed in', claude, draft.claude, value => draft.claude = value)}
          <div hidden={!opened.Claude} id="details-Claude">
            <p>Claude uses the existing Anthropic sign-in on this server. These are the configured Claude models. No test prompts have been sent.</p>
            <p>{claude.join(', ')}</p>
            {#if uses(claude).length}<p>Used by {uses(claude).join(', ')}.</p>{/if}
            <p>Removing Claude here leaves the server credentials in place. You can add it again.</p>
            <Button class="min-h-11" variant="outline" onclick={() => { draft.claude = null; document.getElementById('add-provider')?.focus(); }}>Remove Claude</Button>
          </div>
        {/if}
        {#if connected}
          {@render row('ChatGPT', 'ChatGPT plan', planStatus, planModels, draft.chatgpt, value => draft.chatgpt = value)}
          <div hidden={!opened.ChatGPT} id="details-ChatGPT">
            {#if uses(planModels).length}<p>Used by {uses(planModels).join(', ')}.</p>{/if}
            {@render chatDetails()}
          </div>
        {/if}
        {#each draft.servers as server (server.name)}
          {@const original = saved.profile.servers.find(s => s.name === server.name)}
          {@const models = draft.models.filter(m => m.server === server.name)}
          {@const home = saved.homeServers?.includes(server.name) && original?.address === server.address}
          {@render row(server.name, server.name, saved.keys.includes(server.name) ? 'Key saved' : home ? 'At home, no key' : 'No key',
            models.map(id), server.enabled, value => server.enabled = value)}
          <div hidden={!opened[server.name]} id={'details-' + server.name}>
            <div class="line">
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
      </section>
      <section>
        <h2>Jobs</h2>
        <p>Choose a model for one job, a group or all jobs that can use it. A task or frame can have its own choice.</p>
        <details>
          <summary>How model settings apply</summary>
          <p>Higher effort can take longer and cost more. Each model uses the closest level it supports at or below your choice. Home servers and unknown models decide for themselves.</p>
          <p>Choosing a level can turn on reasoning for OpenAI, ChatGPT and Gemini even when thinking is off on the server. If one refuses effort, Nous tries once without it and remembers until restart. Only Claude takes a manual thinking budget.</p>
          <p>ChatGPT plan accepts text and local tools only. Nous checks the answer limit locally as the reply arrives because the plan rejects a server limit. Other servers need attachment support for images and documents.</p>
          <p>Tool loading, tool result limits, token budgets and job time limits apply across providers. Web searches use your search service and can leave home even when the model stays at home.</p>
          <p>Nous shortens long conversations using the context size and compaction threshold. It skips ordinary status lines on calls that request thinking.</p>
        </details>
        <div class="fields">
          <label>Default model
            <select bind:value={draft.default}>
              {@render options(draft.default, 'Standard: ' + (saved.standard ?? 'Use existing settings'))}
            </select>
          </label>
          <label>Default effort
            <select bind:value={draft.effort}>
              {@render effortOptions('Use each job’s usual setting')}
            </select>
          </label>
        </div>
        {#if draft.effort}
          <p>{title(draft.default || saved.standard)} · {effortNote(draft.default || saved.standard, draft.effort)}</p>
        {:else if saved.hostEffort}
          <p>Conversations normally use {levels[saved.hostEffort]}. Some jobs leave effort to the model.</p>
        {/if}
        <p>Changing effort makes Claude and OpenAI reread the start of a conversation once, on the next turn.</p>
        {@render consent('default')}
        {#each groups as group}
          {@const members = routes.filter(r => r.job.group === group)}
          {@const jobs = members.map(r => r.job)}
          {@const c = draft.choices[group]}
          {@const own = jobs.filter(j => draft.choices[j.id].model || draft.choices[j.id].fallback || draft.choices[j.id].effort)}
          {@const skipped = members.filter(r => r.skipped.some(s => s.key === group))}
          <div class="group">
            <h3>{group}</h3>
            <div class="fields">
              <label>Model for {group.toLowerCase()}<select bind:value={c.model}>
                {@render options(c.model, draft.default ? 'Default model: ' + title(draft.default) : usualModels(jobs))}
              </select></label>
              <label>If a job fails<select aria-label={'Backup for ' + group} bind:value={c.fallback}>
                {@render options(c.fallback, 'Use each job’s backup', undefined, c.model)}
              </select></label>
            </div>
            {#each skipped as r}
              {@const skip = r.skipped.find(s => s.key === group)}
              <p>{r.job.label} {skip?.why}. {skip?.backup ? (r.second && r.second !== 'stop' ? 'Backup: ' + title(r.second) : 'No backup will run') : 'Model: ' + title(r.model)}.</p>
            {/each}
            {@render consent(group)}
            <details>
              <summary><span>Choose by job ({jobs.length})</span>
                {#if own.length}<span class="own">Own choice: {own.map(j => j.label).join(', ')}</span>{/if}
              </summary>
              {#each members as route (route.job.id)}{@render editor(route)}{/each}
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
        <label>Browser task effort
          <select value={draft.choices.browser_task?.effort || ''} onchange={e => {
            const effort = e.currentTarget.value;
            if (effort) draft.choices.browser_task = { ...empty(), effort };
            else delete draft.choices.browser_task;
          }}>
            {@render effortOptions('Same as default · ' + (levels[draft.effort || 'medium']))}
          </select>
        </label>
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
      {#if conflicts.length}<p class="warn">Choose replacements for {conflicts.join(', ')} before saving.</p>{/if}
      {#if dirty}
      <div class="line">
        <Button class="min-h-11" variant="outline" disabled={busy} onclick={() => { if (saved) show($state.snapshot(saved)); message = error = ''; }}>Discard changes</Button>
        <Button class="min-h-11" disabled={busy || planBusy} onclick={() => save()}>{busy ? 'Working…' : 'Save models'}</Button>
      </div>
      {/if}
    </div>
    {/if}
  {/if}
</div>

<style>
  [hidden] {display:none;}
  .models {display:grid; gap:1rem; grid-template-columns:minmax(0,1fr); max-width: 60rem; margin-inline:auto; overflow-wrap:anywhere;}
  section, .actions {padding:1.25rem; background:var(--surface); border:1px solid var(--border); border-radius:var(--card-radius); box-shadow:var(--card-shadow);}
  fieldset {border:none; padding:0; margin:0; min-width:0; display:grid; gap:1rem; grid-template-columns:minmax(0,1fr);}
  h2, h3, label, summary {font-weight:600; color:var(--text);}
  h2 {font-size:1.1rem;}
  p {margin:.35rem 0; font-size:.9rem; line-height:1.55; color:var(--muted);}
  summary .own {display:inline-block; margin-inline-start:.75rem; color:var(--muted); font-size:.9rem; font-weight:400;}
  a, summary {cursor:pointer; text-decoration:underline; text-underline-offset:.25em;}
  summary {padding:.75rem 0; list-style:none;}
  details[open] summary {color:var(--accent-text);}
  .line h2 {flex:1;}
  .provider {display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.35fr) minmax(0,.7fr) 4.5rem 5rem; gap:.75rem; align-items:center; padding:.65rem 0; border-top:1px solid var(--border);}
  .provider span {font-size:.9rem; color:var(--muted); font-variant-numeric:tabular-nums;}
  .grant {padding-block:.3rem;}
  .grant p {margin-top:0;}
  .server, .group, .job {padding:.9rem 0; border-top:1px solid var(--border); margin-top:.85rem;}
  .group {padding-bottom:0; margin-top:.4rem;}
  .fields, .job {display:grid; gap:.75rem; grid-template-columns:repeat(2,minmax(0,1fr)); margin-block:.75rem;}
  .job {gap:1.5rem;}
  .pair {display:grid; grid-template-columns:minmax(0,1fr) 11rem; gap:.75rem;}
  .effort {font-size:.875rem; color:var(--muted); margin-top:-.4rem;}
  .effort span {display:inline-block; margin-inline-start:.4rem;}
  @media(max-width:900px) { .pair {grid-template-columns:minmax(0,1fr);} }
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
    .provider {grid-template-columns:minmax(0,1fr) auto auto; gap:.15rem .65rem;}
    .provider span {grid-column:1;}
    .provider label {grid-column:2; grid-row:1 / 4;}
    summary .own {display:block; margin:.35rem 0 0;}
    .fields,.job {grid-template-columns:minmax(0,1fr);}
    .job {gap:.6rem;}
    .line {gap:.5rem;}
    .line label:not(.check) {flex-basis:100%;}
  }
</style>
