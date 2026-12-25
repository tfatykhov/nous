<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { VoiceError, VoicePlayer, voiceSettings, type VoiceModel, type VoiceSettings } from '../../lib/readAloud';

  // Deepgram pay-as-you-go thousandths of a dollar per 1,000 characters, checked 2026-12-25.
  const models = {
    flux: { name: 'Flux', mills: 45 },
    'aura-2': { name: 'Aura-2', mills: 30 },
  };
  const choices = Object.keys(models) as VoiceModel[];
  let model = $state<VoiceModel>('aura-2');
  let custom = $state('');
  const validVoice = $derived(/^(aura-2|flux)-[a-z]+-en$/.test(custom) && custom.startsWith(model + '-'));
  let settings = $state<VoiceSettings>();
  const current = $derived(settings?.voices.find(v => v.id === settings?.voice));
  const savedModel = $derived(current?.model ?? 'aura-2');
  let key = $state('');
  let limit = $state<number>();
  let provider = $state('');
  let selected = $state('');
  let busy = $state(false);
  let note = $state('');
  let playing = $state('');
  let player: VoicePlayer | undefined;
  const controller = new AbortController();
  const validLimit = $derived(limit !== undefined && Number.isInteger(limit) && limit >= 0 && limit <= 1000000);

  function stop() {
    player?.stop();
    player = undefined;
    playing = '';
  }

  onMount(() => { void save(); });
  onDestroy(() => { controller.abort(); stop(); });

  async function save(change?: object) {
    if (busy) return;
    stop();
    busy = true;
    note = '';
    try {
      settings = await voiceSettings(controller.signal, change);
      if (!change || 'voice' in change) {
        model = savedModel;
        custom = '';
      }
      if (!change || 'daily_limit' in change) limit = settings.daily_limit;
      if (change && 'key' in change) key = '';
    } catch (error) {
      note = error instanceof VoiceError ? error.message : 'Could not reach Nous. Try again.';
    } finally {
      // Restore both radio groups from the last confirmed response on failure.
      provider = settings?.provider ?? '';
      selected = settings?.voice ?? '';
      busy = false;
    }
  }

  function removeKey() {
    if (confirm('Remove the Deepgram key? Read aloud will use the device voice on all devices.')) {
      void save({ key: null });
    }
  }

  async function preview(id: string) {
    const again = playing === id;
    stop();
    if (again) return;
    playing = id;
    note = '';
    const sample = player = new VoicePlayer();
    try {
      await sample.play({ preview: true, voice: id });
    } catch (error) {
      if (sample === player) note = error instanceof VoiceError ? error.message : 'Could not play the sample.';
    } finally {
      if (sample === player) {
        stop();
        // Samples count too.
        const updated = await voiceSettings(controller.signal).catch(() => null);
        if (settings && updated) { settings.used_today = updated.used_today; settings.usable = updated.usable; }
      }
    }
  }
</script>

<section aria-label="Read aloud voice" class="voice">
  <div class="row">
    <h4>Read aloud voice</h4>
    {#if settings}
      <fieldset disabled={busy} aria-label="Voice for all devices" class="choice">
        {#each ['device', 'deepgram'] as option}
          <label class:on={settings.provider === option}>
            <input type="radio" name="read-aloud" value={option} bind:group={provider}
              onchange={() => save({ provider: option })} />
            {option === 'device' ? 'Device voice' : 'Deepgram'}
          </label>
        {/each}
      </fieldset>
    {:else if !busy}
      <Button class="max-md:min-h-11" variant="outline" size="sm" onclick={() => save()}>Retry</Button>
    {/if}
  </div>
  {#if settings}
    <p>Use the same choice on all devices. The device voice keeps the text on your device.
      With Deepgram, Nous sends the reply text to Deepgram when you ask it to read.
      On the web, Read replies aloud needs Deepgram. Automatic reading counts toward the daily limit.</p>
    {#if settings.provider === 'deepgram' || settings.key_stored}
      <div class="row">
        <label for="voice-key">Deepgram key</label>
        <form onsubmit={(event) => { event.preventDefault(); void save({ key: key.trim() }); }}>
          {#if settings.key_stored}<span>Key stored</span>{/if}
          {#if settings.can_store_key}
            <input id="voice-key" type="password" autocomplete="new-password" bind:value={key}
              placeholder={settings.key_stored ? 'New key' : 'Enter a key'} />
            <Button class="max-md:min-h-11" type="submit" size="sm" disabled={busy || key.trim().length < 8}>
              {settings.key_stored ? 'Replace' : 'Save key'}
            </Button>
          {/if}
          {#if settings.key_stored}
            <Button class="max-md:min-h-11" variant="outline" size="sm" disabled={busy} onclick={removeKey}>Remove key</Button>
          {/if}
        </form>
      </div>
      {#if !settings.can_store_key}
        <p role="status">Set up the server’s credential file before saving a key.</p>
      {/if}
    {/if}
    {#if settings.provider === 'deepgram'}
      <fieldset class="models" disabled={busy}>
        <legend>Voice model</legend>
        {#each choices as option}
          <label>
            <input type="radio" name="voice-model" value={option} bind:group={model} aria-label={models[option].name}
              onchange={() => { stop(); custom = ''; note = ''; }} />
            <strong>{models[option].name}</strong>
            <span>{option === 'flux' ? 'Newer, more expressive. ' : ''}About ${models[option].mills / 1000} per 1,000 characters.</span>
          </label>
        {/each}
      </fieldset>
      <div class="row">
        <label for="voice-limit">Daily character limit</label>
        <form onsubmit={(event) => { event.preventDefault(); if (validLimit) void save({ daily_limit: limit }); }}>
          <input id="voice-limit" type="number" min="0" max="1000000" step="1" bind:value={limit} required />
          <Button class="max-md:min-h-11" size="sm" type="submit" disabled={busy || !validLimit || limit === settings.daily_limit}>Save limit</Button>
        </form>
      </div>
      <p>At most about ${(Math.ceil(settings.daily_limit * models[savedModel].mills / 10000) / 100).toFixed(2)} a day with {models[savedModel].name}.</p>
      <p>{settings.used_today.toLocaleString()} of {settings.daily_limit.toLocaleString()} characters used today, including samples.
        The count resets at midnight UTC.</p>
      {#if !settings.usable}
        <p role="status">{settings.used_today >= settings.daily_limit ? 'Daily limit reached.' :
          settings.key_stored ? 'Nous cannot open the stored key.' : 'Save a key to use Deepgram.'} Read aloud will use the device voice.</p>
      {/if}
      <fieldset class="voices" disabled={busy}>
        <legend>{models[model].name} voices</legend>
        {#if current && model !== savedModel}
          <p>Still using {current.name} from {models[savedModel].name}. Choose a voice below to switch.</p>
        {/if}
        {#each settings.voices.filter(v => (v.model ?? 'aura-2') === model) as voice}
          <div class="row">
            <label><input type="radio" name="english-voice" value={voice.id} bind:group={selected}
              onchange={() => save({ voice: voice.id })} />{voice.name}
              {#if voice.accent}<span>{voice.accent}</span>{/if}
            </label>
            <Button class="max-md:min-h-11" variant="outline" size="sm" aria-label={(playing === voice.id ? 'Stop ' : 'Try ') + voice.name}
              disabled={!settings.usable} onclick={() => preview(voice.id)}>{playing === voice.id ? 'Stop' : 'Try it'}</Button>
          </div>
        {/each}
        <form class="custom" onsubmit={(event) => { event.preventDefault(); if (validVoice) void save({ voice: custom }); }}>
          <label for="voice-name">Another voice</label>
          <input id="voice-name" type="text" bind:value={custom} autocapitalize="none" spellcheck="false"
            placeholder={model === 'flux' ? 'flux-sienna-en' : 'aura-2-thalia-en'}
            oninput={() => { stop(); note = ''; }} />
          <Button class="max-md:min-h-11" variant="outline" size="sm" disabled={!validVoice || !settings.usable}
            aria-label={playing && playing === custom ? 'Stop sample' : 'Try another voice'}
            onclick={() => preview(custom)}>{playing && playing === custom ? 'Stop' : 'Try it'}</Button>
          <Button class="max-md:min-h-11" type="submit" size="sm" disabled={!validVoice || custom === settings.voice}>Use voice</Button>
        </form>
        {#if custom && !validVoice}<p>Use the full English voice name, such as {model === 'flux' ? 'flux-sienna-en' : 'aura-2-thalia-en'}.</p>{/if}
      </fieldset>
    {/if}
  {:else if busy}
    <p>Loading voices…</p>
  {/if}
  {#if note}<p class="problem" role="alert">{note}</p>{/if}
</section>

<style>
  .voice { border-top: 1px solid var(--border); padding: 0.875rem 0; font-size: 0.875rem; }
  h4, legend { font: inherit; font-weight: 600; margin: 0; padding: 0; }
  p, span { color: var(--muted); line-height: 1.5; font-size: 0.8125rem; max-width: 68ch; margin: 0.375rem 0 0; }
  span { margin: 0; }
  .problem { color: var(--save-err); }
  .row, form, label { display: flex; align-items: center; flex-wrap: wrap; gap: 0.5rem; min-width: 0; }
  .row { justify-content: space-between; }
  .voice > .row + p + .row, .voices { margin-top: 1rem; }
  fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
  .choice { display: flex; background: var(--wash); padding: 2px; border-radius: var(--ctl-radius); }
  .choice label { position: relative; padding: 0.375rem 0.75rem; border-radius: var(--ctl-radius); font-size: 0.8125rem; }
  .choice input { position: absolute; opacity: 0; }
  .choice label.on { background: var(--surface); box-shadow: var(--card-shadow); font-weight: 600; }
  .choice label:has(input:focus-visible), form input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .models { margin: 1rem 0; }
  .models label { display: grid; grid-template-columns: auto 5rem 1fr; min-height: 2.75rem; }
  .voices .row { min-height: 2.75rem; }
  .voices label { overflow-wrap: anywhere; }
  .custom { border-top: 1px solid var(--border); padding-top: 0.75rem; }
  .custom input { flex: 1 1 10rem; min-width: 0; }
  .voices .row + .row { border-top: 1px solid var(--border); }
  .voices .row label { min-height: 2.75rem; }
  label { cursor: pointer; }
  form input { width: 10rem; height: 2rem; border-radius: var(--radius-sm); padding: 0 0.5rem; background: var(--surface);
    border: 1px solid var(--field-border); color: var(--text); font: inherit; }
  @media(max-width: 767px) {
    .models label { grid-template-columns: auto 1fr; row-gap: 0; padding: 0.375rem 0; }
    .models span { grid-column: 2; }
    .custom label, .custom input { flex-basis: 100%; }
    form input, .choice label { min-height: 2.75rem; }
    .voices .row { padding: 0.25rem 0; }
  }
</style>
