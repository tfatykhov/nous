<script lang="ts">
  import { apiRequest, type ApiAnswerError } from '$lib/api';
  import { Button } from '$lib/ui/button';
  import Models from './Models.svelte';
  import SignOut from './SignOut.svelte';

  let { stage }: { stage: string } = $props();
  let secret = $state('');
  let password = $state('');
  let busy = $state(false);
  let error = $state('');

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy || !secret) return;
    error = '';
    busy = true;
    try {
      const result = await apiRequest<{password?: string}>('/owner/login', 'POST', {secret: secret.trim()});
      if (result.password) password = result.password;
      else location.reload();
    } catch (e) {
      error = ((e as ApiAnswerError).body as {error?: string})?.error ?? 'Could not sign in. Reload the page and try again.';
    } finally {
      secret = '';
      busy = false;
    }
  }
</script>

<svelte:head><title>{stage === 'login' ? 'Sign in to Nous' : 'Set up Nous'}</title></svelte:head>

{#if stage === 'claimed'}
  <main>
    <div class="top"><h1 class="page-h1">Set up Nous</h1><SignOut /></div>
    <Models setup />
  </main>
{:else}
  <main class="entry">
    <section>
      {#if password}
        <h1 class="page-h1">Save your owner password</h1>
        <p>Nous will only show it once. Keep it in your password manager.</p>
        <code>{password}</code>
        <p>If you lose it, the only way back in is to run this command on the host.</p>
        <code>docker compose exec nous python -m nous.owner_login reset</code>
        <Button class="min-h-11" onclick={() => { password = ''; location.reload(); }}>I saved it. Choose a model</Button>
      {:else}
        <h1 class="page-h1">{stage === 'new' ? 'Set up Nous' : 'Sign in to Nous'}</h1>
        {#if stage === 'new'}
          <p>No model chosen yet. Work will wait until you finish setup.</p>
          <p>Find the latest one-time code in the startup log on the host.</p>
          <code>docker compose logs nous</code>
        {/if}
        <p>On plain HTTP, someone on your network could read your code, password and keys. Use a trusted network or HTTPS.</p>
        <form onsubmit={submit}>
          <label>{stage === 'new' ? 'One-time code' : 'Owner password'}
            <input type="password" required maxlength="128" autocomplete={stage === 'new' ? 'off' : 'current-password'} bind:value={secret} />
          </label>
          {#if error}<p role="alert">{error}</p>{/if}
          <Button type="submit" class="min-h-11" disabled={busy || !secret}>{busy ? 'Checking…' : stage === 'new' ? 'Create owner sign-in' : 'Sign in'}</Button>
        </form>
      {/if}
    </section>
  </main>
{/if}

<style>
  main { max-width:62rem; margin:auto; padding:1rem; }
  .top { display:flex; justify-content:space-between; align-items:center; gap:1rem; margin-block:1rem; }
  .entry { max-width:31rem; padding-top:clamp(1rem,12vh,8rem); }
  section, form, label { display:grid; gap:1rem; min-width:0; grid-template-columns:minmax(0,1fr); }
  section { border-radius:var(--card-radius); padding:clamp(1rem,5vw,2rem); background:var(--surface); box-shadow:var(--card-shadow); }
  label { gap:.4rem; font-weight:600; }
  code { white-space:normal; overflow-wrap:anywhere; background:var(--bg); padding:.75rem; border-radius:var(--radius-sm); user-select:all; }
  input { padding:.75rem; min-height:2.75rem; border:1px solid var(--field-border); border-radius:var(--radius-sm); font:inherit; }
  [role="alert"] { color:var(--err-text); }
</style>
