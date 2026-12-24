<script module lang="ts">
  import type { Part } from './talk.svelte';

  export interface MediaPart extends Part {
    type: 'web_media';
    kind: 'picture' | 'video';
    title: string;
    url: string;
    site: string;
  }
</script>

<script lang="ts">
  import RemoteGate from './catalog/RemoteGate.svelte';
  import LargeView from './LargeView.svelte';
  import { foreignHost } from './remote';
  import { classifyVideoUrl } from './video';

  let { media }: { media: MediaPart } = $props();
  const video = $derived(media.kind === 'video' ? classifyVideoUrl(media.url) : null);
  const src = $derived(video && video.kind !== 'none' ? video.src : media.url);
  // Even an absolute address on our own origin needs a press for this particular item.
  const host = $derived(foreignHost(src) ?? media.site);
  let failed = $state(false);
  let large = $state<LargeView>();
  let opener = $state<HTMLButtonElement>();
</script>

{#snippet link()}
  <a href={media.url} target="_blank" rel="noopener noreferrer">Open {media.site}</a>
{/snippet}

<figure>
  <figcaption>{media.title}</figcaption>
  {#if !/^https:\/\//i.test(media.url)}
    <span>Address unavailable</span>
  {:else if failed || video?.kind === 'none'}
    {@render link()}
  {:else}
    <RemoteGate what={media.kind} hosts={[host]} provider={video?.kind === 'embed' ? video.provider : undefined}
      key={src} size={video ? 'video' : 'largeFeature'} about={media.title}>
      {#snippet children(focusAfterPress)}
        {#if video?.kind === 'embed'}
          <iframe
            {src}
            title={media.title}
            sandbox="allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox"
            allow="encrypted-media; picture-in-picture; fullscreen"
            allowfullscreen
            referrerpolicy="strict-origin-when-cross-origin"
            loading="lazy"
            {@attach focusAfterPress}
          ></iframe>
        {:else if video?.kind === 'video'}
          <!-- The supplied clip has no separate caption track. -->
          <!-- svelte-ignore a11y_media_has_caption -->
          <video {src} controls playsinline preload="metadata" aria-label={media.title}
            onerror={() => failed = true} {@attach focusAfterPress}></video>
        {:else}
          <button type="button" bind:this={opener} aria-haspopup="dialog" onclick={() => large?.show()}
            {@attach focusAfterPress}>
            <img {src} alt={media.title} referrerpolicy="no-referrer" onerror={() => failed = true}
              onload={() => { if (document.activeElement === opener) large?.show(); }} />
          </button>
          <LargeView bind:this={large} {src} alt={media.title} name={media.title} onclose={() => opener?.focus({ preventScroll: true })}>
            {@render link()}
          </LargeView>
        {/if}
      {/snippet}
    </RemoteGate>
  {/if}
</figure>

<style>
  figure { margin: 0; width: min(100%, 36rem); overflow-wrap: anywhere; }
  figcaption { margin-bottom: 0.5rem; font-weight: 600; }
  iframe, video {
    display: block;
    width: 100%;
    aspect-ratio: 16 / 9;
    background: var(--video-bg);
    border-radius: var(--radius-md);
    border: 0;
  }
  button { display: block; padding: 0; border: 0; background: none; max-width: 100%; cursor: zoom-in; }
  img { display: block; max-width: 100%; max-height: 340px; border-radius: var(--radius-md); }
  a { display: inline-block; padding-block: 0.75rem; color: inherit; text-underline-offset: 0.25em; }
  :is(a, button):focus-visible { outline: 2px solid currentColor; outline-offset: 2px; }
</style>
