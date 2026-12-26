<script lang="ts">
  import { Button } from '$lib/ui/button';
  import { tick } from 'svelte';
  import { managePlan, permissions, readModels, type Plan } from '$lib/providers';
  import type { ApiAnswerError } from '$lib/api';

  let { plan, changed, busy = $bindable(false) }: {
    plan: Plan; changed: (value: Plan) => void; busy?: boolean;
  } = $props();
  const usage = 'https://chatgpt.com/settings/usage';
  // On Windows python3 opens the Microsoft Store.
  const python = navigator.userAgent.includes('Windows') ? 'py' : 'python3';
  let instructions = $state<HTMLElement>();
  let removing = $state(false);
  async function connect(ref: string) {
    connecting = ref;
    await tick();
    instructions?.focus();
    instructions?.scrollIntoView?.({ block: 'nearest' });
  }
  const active = $derived(plan.accounts.find(a => a.id === plan.active));
  let connecting = $state<string>();
  let notice = $state('');
  let welcome = $state<HTMLDialogElement>();
  $effect(() => {
    if (active?.welcome && welcome && !welcome.open) welcome.showModal();
    if (!active?.welcome && welcome?.open) welcome.close();
  });

  async function change(action: string, details = {}, account = plan.active) {
    if (busy) return;
    busy = true;
    notice = '';
    try {
      if (action === 'reload') {
        const state = (await readModels()).plan;
        if (state) changed(state);
        if (!state?.accounts.length) notice = 'No account found. Finish sign-in on your PC first.';
        else connecting = undefined;
      } else if (account && plan.revision != null) {
        const update = await managePlan(plan.revision, account, action, details);
        if (action === 'remove' || action === 'select') {
          connecting = undefined;
          removing = false;
        }
        changed(update.plan);
        notice = update.warning;
        if (action === 'models' && !update.plan.models?.length) notice = 'No eligible models were listed.';
      }
    } catch (e) {
      notice = ((e as ApiAnswerError).body as {error?: string})?.error ?? 'Could not update ChatGPT. Check your connection.';
      try {
        const state = (await readModels()).plan;
        if (state) changed(state);
      } catch { /* Keep the last known settings and the original error. */ }
    } finally { busy = false; }
  }
</script>

<div class="plan">
  <div class="line">
    <h3>Accounts and plan usage</h3>
    <a href={usage} target="_blank" rel="noreferrer">Manage usage</a>
  </div>
  {#if !plan.available}
    <p>Sign-in needs a private owner volume and a separate user for agent commands. In Compose, set <code>NOUS_COMMAND_USER=nous-shell</code> and restart the API. Browser setup does this automatically.</p>
  {:else}
    <p>Use this only on a machine you control yourself. It is unsuitable for a hosted service.</p>
    <p>OpenAI receives your prompts, history, memories and tool results for these requests. OpenAI's pages for this sign-in do not say whether content is used for training. <a href="https://chatgpt.com/settings/data-controls" target="_blank" rel="noreferrer">Data controls</a></p>
    <p>Eligible requests use your ChatGPT plan or credit balance. Check your limits and automatic credit purchases before connecting. After 30 days without renewal, sign in again.</p>
    <fieldset disabled={busy}>
      {#if plan.accounts.length}
        <label>Active ChatGPT account
          <select value={active?.id ?? ''} onchange={e => void change('select', {}, e.currentTarget.value)}>
            {#if !active}<option value="" disabled>Choose an account</option>{/if}
            {#each plan.accounts as account}
              <option value={account.id}>{account.label}</option>
            {/each}
          </select>
        </label>
      {/if}
      {#if active}
        {#if active.status === 'paused'}
          <div class="warning">
            <h3>ChatGPT plan limit reached</h3>
            <p>Requests are paused. The limit may apply only to Nous. Check usage before resuming.</p>
            <div class="line">
              <a class="primary" href={usage} target="_blank" rel="noreferrer">Manage usage</a>
              <Button variant="outline" onclick={() => change('resume')}>Resume requests</Button>
            </div>
          </div>
        {:else if active.status === 'offline'}
          <p>Signed out. Sign in again to use this account.</p>
        {:else if active.status === 'limited'}
          <p>Signed in without plan access. Sign in again to allow plan use.</p>
        {:else if active.status === 'ineligible'}
          <p>ChatGPT plan access is unavailable for this account or workspace. Check your workspace policy.</p>
        {:else}
          <div class="line">
            <h3>Models</h3>
            <Button class="min-h-11" variant="outline" onclick={() => change('models')}>{plan.models?.length ? 'Refresh models' : 'List models'}</Button>
          </div>
          <p>{plan.models?.map(m => m.name).join(', ') || 'List the available models to choose one under Jobs.'}</p>
          <p>These models come from your account. Listing them sends no test prompts. Only text and local tools are supported. If a request fails, only a backup you chose can run, before any visible output.</p>
        {/if}
        {#if active.status === 'ready' || active.grants.length}
          <details open={active.grants.length > 0}>
            <summary>Permission to work without you</summary>
            <p>Only owner chat is allowed at first. Each switch immediately authorizes this account to send that work to OpenAI and spend plan usage or credits, including as a backup. Choose the models under Jobs.</p>
            {#each permissions as [group, label]}
              <label class="switch">
                <input type="checkbox" checked={active.grants.includes(group)}
                  onchange={e => {
                    const allow = e.currentTarget.checked;
                    e.currentTarget.checked = !allow;
                    void change('consent', { group, allow });
                  }} />
                {label}
              </label>
            {/each}
          </details>
        {/if}
      {/if}
      <div class="line">
        <Button class="min-h-11" variant={active?.status === 'ready' ? 'ghost' : 'outline'}
          onclick={() => connect(active?.id ?? '')}>{active?.status === 'ready' ? 'Sign in again' : 'Continue with ChatGPT'}</Button>
        {#if active}
          <Button variant="ghost" onclick={() => connect('')}>Add account</Button>
          {#if active.status !== 'offline'}
            <Button variant="ghost" onclick={() => change('disconnect')}>Disconnect</Button>
          {/if}
          <Button variant="ghost" onclick={() => removing = true}>Remove account</Button>
        {/if}
      </div>
      {#if removing && active}
        <div class="warning">
          <p>Removing {active.label} signs it out and deletes its saved connection immediately. To use it again, sign in from a PC.</p>
          <div class="line">
            <Button variant="outline" onclick={() => removing = false}>Cancel</Button>
            <Button variant="destructive" onclick={() => change('remove')}>Remove now</Button>
          </div>
        </div>
      {/if}
      {#if connecting != null}
        <div class="setup">
          <h3 tabindex="-1" bind:this={instructions}>{connecting ? 'Sign in again' : 'Connect from a PC'}</h3>
          <p>On a PC with Python 3 and verified SSH access to your server, <a href="/settings/models/chatgpt/helper.py" download="nous-chatgpt.py">download the sign-in helper</a>. If you are on a phone or tablet, open this page on that PC.</p>
          <p>In the download folder, run this command with your own SSH destination in place of user@server. Your browser will open. The helper sends the sign-in to Nous over SSH.</p>
          <code>{python} nous-chatgpt.py user@server{connecting ? ' --account ' + connecting : ''}</code>
          <Button class="min-h-11" onclick={() => change('reload')}>Check sign-in</Button>
        </div>
      {/if}
    </fieldset>
    {#if busy}<p role="status">Updating ChatGPT…</p>{/if}
    {#if notice}<p role="alert">{notice}</p>{/if}
    <dialog bind:this={welcome} aria-labelledby="plan-welcome" oncancel={e => { e.preventDefault(); void change('welcome'); }}>
      <h2 id="plan-welcome">Welcome to ChatGPT in Nous</h2>
      <p>Eligible requests you assign to ChatGPT use your plan. Review your limits and credit settings at any time.</p>
      {#if notice}<p role="alert">{notice}</p>{/if}
      <div class="line">
        <a href={usage} target="_blank" rel="noreferrer">Manage usage</a>
        <Button disabled={busy} onclick={() => change('welcome')}>Got it</Button>
      </div>
    </dialog>
  {/if}
</div>

<style>
  .plan, fieldset, .setup {display:grid; gap:.75rem; grid-template-columns:minmax(0,1fr); min-width:0;}
  fieldset {margin:0; padding:0; border:none;}
  .line {display:flex; flex-wrap:wrap; align-items:center; gap:.7rem;}
  .line h3 {flex:1; min-width:10rem;}
  h2, h3, label, summary {font-weight:600; color:var(--text);}
  h2 {font-size:1.1rem;}
  p {font-size:.9rem; line-height:1.55; color:var(--muted);}
  label {display:grid; gap:.35rem; font-size:.9rem;}
  select {min-width:0; min-height:2.75rem; padding:.5rem; background:var(--surface); border:1px solid var(--field-border); border-radius:var(--radius-sm); font-weight:400;}
  a, summary {cursor:pointer; text-decoration:underline; text-underline-offset:.25em; color:var(--accent-text);}
  summary {padding-block:.75rem;}
  .switch {display:flex; gap:.6rem; align-items:center; min-height:2.75rem;}
  input {width:1.125rem; height:1.125rem;}
  .setup, .warning {padding:1rem; background:var(--bg); border-radius:var(--radius-sm);}
  .primary {font-weight:600;}
  code {overflow-wrap:anywhere;}
  dialog {margin:auto; border:1px solid var(--border); width:min(26rem,92vw); padding:1.5rem; background:var(--surface); color:var(--text); border-radius:var(--card-radius);}
  dialog p {margin-block:1rem;}
  dialog::backdrop {background:color-mix(in srgb, var(--text) 45%, transparent);}
</style>
