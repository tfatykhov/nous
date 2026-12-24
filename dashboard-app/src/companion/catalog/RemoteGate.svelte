<script lang="ts">
  // Holds back a picture or video from another address until one press.
  // `hosts` lists every foreign host the content would contact (empty: render
  // at once). The press is remembered per `key` (the address) in this
  // component only, so a new address asks again and a reload asks again.
  // After a press the content takes focus, since the button that had it is gone.
  import { untrack } from 'svelte';
  import PlaySign from '../PlaySign.svelte';
  import type { VideoSource } from '../video';
  import type { Attachment } from 'svelte/attachments';
  import type { Snippet } from 'svelte';

  let {
    what,
    hosts,
    embed,
    key,
    size,
    about = '',
    grow = null,
    children,
  }: {
    what: 'picture' | 'video';
    hosts: readonly string[];
    embed?: Extract<VideoSource, { kind: 'embed' }>;
    key: string;
    /** The content's own size class, so the button holds the space it will fill. */
    size: string;
    /** What the content shows, for a screen reader: several buttons can name the same host. */
    about?: string;
    grow?: number | null;
    children: Snippet<[Attachment<HTMLElement>]>;
  } = $props();

  let shownFor = $state('');
  const shown = $derived(hosts.length === 0 || shownFor === key);
  // The canonical embed source contains only the classified provider id and a fixed query.
  const provider = $derived(embed?.provider);
  const preview = $derived(embed
    ? '/companion/previews/' + embed.provider + '-' + new URL(embed.src).pathname.split('/').at(-1)
    : null);
  let missing = $state<string | null>(null);
  const site = $derived(provider === 'youtube' ? 'YouTube' : provider === 'vimeo' ? 'Vimeo' : hosts.join(' and '));
  const label = $derived(what === 'video' ? `Play video from ${site}` : `Show picture from ${site}`);
  const small = $derived(size === 'icon' || size === 'avatar' || size === 'smallFeature');
  const focusAfterPress: Attachment<HTMLElement> = (node) => {
    if (untrack(() => shownFor === key)) node.focus();
  };

  function press(event: MouseEvent) {
    // A picture can sit in a Button or a Modal's trigger: this press is not theirs.
    event.stopPropagation();
    shownFor = key;
  }
</script>

{#if shown}
  {@render children(focusAfterPress)}
{:else}
  <button
    type="button"
    class="gate {size}"
    class:small
    class:preview={preview && preview !== missing}
    style:flex-grow={grow}
    aria-label={about ? `${label}: ${about}` : label}
    title={small ? label : undefined}
    onclick={press}
  >
    {#if preview && preview !== missing}
      {#key preview}
        <img src={preview} alt="" loading="lazy" referrerpolicy="no-referrer"
          onerror={(event) => missing = event.currentTarget.getAttribute('src')} />
      {/key}
      <PlaySign label={site} />
    {:else}
      {small ? 'Show' : label}
    {/if}
  </button>
{/if}

<style>
  .gate {
    display: flex;
    align-items: safe center;
    overflow: auto; /* a very long address scrolls inside its box */
    justify-content: center;
    box-sizing: border-box;
    max-width: 100%;
    min-height: var(--tap-min);
    padding: 0.45rem 0.9rem;
    font: inherit;
    font-size: 0.9em;
    text-align: center;
    overflow-wrap: anywhere;
    color: var(--text);
    background: var(--surface-hover);
    border: 1px solid var(--ctl-border);
    border-radius: var(--radius-md);
    cursor: pointer;
    transition: var(--transition);
  }
  .gate:hover {
    border-color: var(--accent);
  }
  .gate:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  /* The boxes of the loaded picture or video, so the page hardly moves: a
     picture is taken as 3 to 2 up to its greatest height. Icon and avatar are
     smaller than a tap target; they take the tap size. */
  .gate.small {
    flex: none;
    width: fit-content;
    min-width: var(--tap-min);
    padding: 0.25rem;
  }
  .gate.avatar {
    border-radius: 999px;
  }
  .gate.smallFeature {
    min-width: 96px;
    min-height: 96px;
  }
  .gate.header {
    width: 100%;
    min-height: 160px;
  }
  .gate.mediumFeature,
  .gate.largeFeature {
    width: 100%;
    aspect-ratio: 3 / 2;
    max-height: 220px;
  }
  .gate.largeFeature {
    max-height: 340px;
  }
  /* Older card themes set --tap-min to auto. Keep a full touch target even when the JPEG is missing. */
  .gate.video, .gate.picture { width: 100%; min-height: 44px; }
  .gate.preview {
    position: relative;
    display: grid;
    place-items: center;
    aspect-ratio: 16 / 9;
    padding: 0;
    overflow: hidden;
    isolation: isolate;
  }
  .preview img {
    position: absolute;
    inset: 0;
    z-index: -1;
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
</style>
