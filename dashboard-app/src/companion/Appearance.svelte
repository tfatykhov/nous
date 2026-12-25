<script lang="ts">
  import { onMount } from 'svelte';

  const options = [['device', 'Same as device'], ['light', 'Light'], ['dark', 'Dark']] as const;
  type Choice = typeof options[number][0];
  const root = document.documentElement;
  const device = window.matchMedia?.('(prefers-color-scheme: dark)');
  let choice = $state(root.dataset.preference ?? 'device');
  let menu: HTMLDetailsElement;
  let trigger: HTMLElement;

  function apply() {
    const appearance = choice === 'device' ? (device?.matches ? 'dark' : 'light') : choice;
    root.dataset.preference = choice;
    root.dataset.appearance = appearance;
    root.style.colorScheme = appearance;
  }

  function choose(value: Choice, confirm = true) {
    choice = value;
    apply();
    if (confirm) closeMenu();
    try {
      localStorage.setItem('nous.companion.appearance', value);
    } catch {
      // Storage may be disabled. The selection still lasts for this page.
    }
  }

  function navigate(event: KeyboardEvent, index: number) {
    const step = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
    if (step) {
      event.preventDefault();
      const next = (index + step + options.length) % options.length;
      choose(options[next][0], false);
      menu.querySelectorAll('input')[next].focus();
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      choose(options[index][0]);
    }
  }

  onMount(() => {
    apply();
    device?.addEventListener?.('change', apply);
    return () => device?.removeEventListener?.('change', apply);
  });

  function dismiss(event: Event) {
    if (!menu.open || menu.contains(event.target as Node)) return;
    // Tab and outside controls keep the focus they just received.
    if (event.type === 'focusin') menu.open = false;
    else closeMenu();
  }

  function closeMenu() {
    menu.open = false;
    trigger.focus();
  }

  function escape(event: KeyboardEvent) {
    if (menu.open && event.key === 'Escape') closeMenu();
  }
</script>

<svelte:window onclick={dismiss} onfocusin={dismiss} onkeydown={escape} />

<details bind:this={menu}>
  <summary bind:this={trigger}>Appearance</summary>
  <fieldset>
    <legend>Appearance</legend>
    {#each options as [value, label], index}
      <label>
        <input type="radio" name="appearance" {value} checked={choice === value}
          onkeydown={event => navigate(event, index)} onclick={() => choose(value)} />
        {label}
      </label>
    {/each}
  </fieldset>
</details>

<style>
  summary {
    display: flex;
    align-items: center;
    min-height: 44px;
    cursor: pointer;
    list-style: none;
    border-radius: var(--ctl-radius);
    font-size: 0.875rem;
    font-weight: 600;
    padding-inline: 0.5rem;
  }
  @media (max-width: 420px) {
    summary { font-size: 0.8125rem; padding-inline: 0.125rem; }
  }
  summary::-webkit-details-marker { display: none; }
  summary:hover, details[open] summary { text-decoration: underline; text-underline-offset: 0.25em; }
  summary:focus-visible { outline: 2px solid currentColor; }
  fieldset {
    position: absolute;
    inset: 100% 0 auto auto;
    margin: 0;
    padding: 0.5rem;
    min-inline-size: 0;
    width: min(15rem, 100%);
    max-height: 60dvh;
    overflow: auto;
    background: var(--surface);
    color: var(--text);
    border-radius: var(--radius);
    border: var(--card-border);
    box-shadow: var(--card-shadow);
  }
  legend {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
  }
  label {
    min-height: 44px;
    display: flex;
    align-items: center;
    gap: 0.75rem;
    padding: 0.25rem 0.75rem;
    border-radius: var(--radius-md);
    cursor: pointer;
  }
  label:hover { background: var(--surface-hover); }
  label:has(:focus-visible) { outline: var(--field-focus); }
  input { margin: 0; accent-color: var(--accent); }
</style>
