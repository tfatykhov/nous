<script lang="ts">
  // F092: companion shell — surface feed + focused deep-link view.
  //
  // Routing is ~25 own lines, NOT a reuse of src/lib/router.ts: that router
  // validates against a closed ROUTES union and would send arbitrary
  // surface ids to 'overview'. The hashchange listener is removed with the
  // shell, so mounts (tests, HMR) never stack listeners.
  import { onMount, tick, untrack } from 'svelte';
  import { chat } from './talk.svelte';
  import Chat from './Chat.svelte';
  import type { Upload } from './ChatUploads.svelte';
  import Appearance from './Appearance.svelte';
  import Updates from './Updates.svelte';
  import { resolveDynamic, toDisplayString } from './functions';
  import InstallPrompt from './InstallPrompt.svelte';
  import CardWork from './CardWork.svelte';
  import Renderer from './Renderer.svelte';
  import { store } from './store.svelte';
  import { transport } from './transport';

  type View = { view: 'feed' } | { view: 'chat'; earlier?: string } | { view: 'updates'; id?: number } | { view: 'surface'; id: string };

  function parseHash(): View {
    const h = location.hash;
    // #/s/<id> (Phase 1) and #/a/<id> (F092.1 §7 per-app deep links) are
    // aliases — an app is a surface; the /companion/a/<id> server route
    // redirects into the latter.
    const m = /^#\/[sa]\/(.+)$/.exec(h);
    if (m) return { view: 'surface', id: decodeURIComponent(m[1]) };
    const update = /^#\/updates(?:\/(\d+))?$/.exec(h);
    if (update) return { view: 'updates', id: update[1] ? Number(update[1]) : undefined };
    const earlier = /^#\/chat\/earlier(?:\/([a-zA-Z0-9_-]+(?:\/message\/[1-9]\d*)?))?$/.exec(h);
    if (earlier) return { view: 'chat', earlier: earlier[1] ?? '' };
    if (h === '#/chat') return { view: 'chat' };
    return { view: 'feed' };
  }

  const KIND_LABELS: Record<string, string> = {
    micro_app: 'app',
    page: 'page',
    approval_gate: 'approval',
    action_review: 'review',
    heartbeat_findings: 'findings',
    decision_sweep: 'decisions',
    dag_monitor: 'DAG',
    memory_graph: 'graph',
    intention_proposal: 'proposal',
    intention_question: 'question',
    intention_active: 'intentions',
  };

  function kindOf(surfaceId: string): string {
    // Surface ids are minted as nous:<origin>:<kind>:<hex> — the kind
    // segment is stable for the surface's lifetime.
    return surfaceId.split(':')[2] ?? '';
  }

  /** List labels are cut at ~two dozen characters, so one never fills the list's width.
   * Cut on a word boundary when one is close to the limit, else hard-cut. */
  const CHIP_MAX = 22;
  function shorten(title: string): string {
    const t = title.replace(/\s+/g, ' ').trim();
    // Cut on GRAPHEME CLUSTERS. `slice` counts UTF-16 units and splits a
    // surrogate pair; `[...t]` counts code points and still splits a cluster —
    // a flag is two regional indicators, and a letter plus a combining mark is
    // two code points that render as one character (codex P2, twice). Only
    // segmentation gets this right; code points remain the fallback where
    // Intl.Segmenter is unavailable, since it is still better than units.
    const units =
      typeof Intl !== 'undefined' && 'Segmenter' in Intl
        ? [...new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(t)].map(
            (s) => s.segment,
          )
        : [...t];
    if (units.length <= CHIP_MAX) return t;
    // Find the word boundary in GRAPHEME units too. `lastIndexOf` returns a
    // UTF-16 offset, which was then compared against the grapheme-based
    // CHIP_MAX \u2014 mixing units, so astral graphemes before a space made the
    // space look far earlier than it is. Two distinct names could collapse to
    // the same truncated chip (codex P2).
    const kept = units.slice(0, CHIP_MAX);
    const sp = kept.lastIndexOf(' ');
    const body = (sp >= CHIP_MAX - 8 ? kept.slice(0, sp) : kept).join('');
    return body.replace(/[\s:,\u2014-]+$/, '') + '\u2026';
  }

  // Functions that only READ and format. An allowlist, not a denylist, so a new
  // effectful function is unsafe by DEFAULT here — the direction that fails
  // safe. `openUrl` is excluded (it calls window.open) and `@index` too (it
  // throws at the null scope a chip resolves in).
  //
  // `formatString` is ALSO excluded, despite being pure itself: its template
  // can encode a call as TEXT — `"${openUrl(url:'…')}"` — which the recursive
  // object check below cannot see, because the payload is a primitive string.
  // It is the sole entry point to the `${…}` scanner (functions.ts:242), so
  // excluding it closes that hole outright. The alternative — a second parser
  // for interpolations — would have to track the real scanner forever, and a
  // drift there means silent unsolicited navigation. A formatString title
  // simply falls back to the record title (codex P2).
  const PURE_TITLE_FNS = new Set([
    'formatNumber',
    'formatCurrency',
    'formatDate',
    'pluralize',
    'length',
    'and',
    'or',
    'not',
    'regex',
    'numeric',
    'email',
  ]);

  /** True when a title can be resolved WITHOUT side effects. Recurses through
   * arguments, because `{call:"formatString", args:{value:{call:"openUrl"}}}`
   * is a pure call wrapping an effectful one — checking only the outer name
   * would wave it straight through. */
  function isPureTitle(v: unknown, depth = 0): boolean {
    if (depth > 6) return false;
    if (v === null || typeof v !== 'object') return true;
    if (Array.isArray(v)) return v.every((x) => isPureTitle(x, depth + 1));
    const call = (v as { call?: unknown }).call;
    if (typeof call === 'string' && !PURE_TITLE_FNS.has(call)) return false;
    return Object.values(v as Record<string, unknown>).every((x) =>
      isPureTitle(x, depth + 1),
    );
  }

  /** An app's AppHeader is structurally mandatory (lint_micro_app: it must
   * be the first top-level child) and its title is authored SHORT for
   * display — "Crypto Note", not the record title "Crypto Note: Six
   * Months, Forward View". That makes it the better chip label, and it
   * needs no server round-trip: it is already in the components we render. */
  function headerTitle(surface: {
    components?: Record<string, { component?: string; title?: unknown; children?: unknown }>;
    dataModel?: unknown;
  }): string {
    const comps = surface.components ?? {};
    // Reach the header THROUGH the current root, the way Renderer does.
    // `updateComponents` merges by id and never deletes, so a refine that
    // replaces the header under a new id leaves the old one as an invisible
    // orphan — and scanning by TYPE returns that stale orphan first, since
    // object insertion order is preserved. The chip would then disagree with
    // the header actually on screen (codex P2).
    const rootChildren = comps['root']?.children;
    const ids = Array.isArray(rootChildren)
      ? rootChildren.filter((c): c is string => typeof c === 'string')
      : [];
    const headerId = ids.find((id) => comps[id]?.component === 'AppHeader');
    const header = headerId ? comps[headerId] : undefined;
    if (!header) return '';
    // Trim whatever we return: a whitespace-only title is truthy and would
    // short-circuit the record-title fallback, landing back on "app".
    const raw = header.title;
    // A LABEL MUST NOT CAUSE EFFECTS. `title` is a DynamicString, so it may
    // hold a function call — and `openUrl` calls `window.open`. Chips resolve
    // EVERY live surface, twice (label + tooltip), so an effectful call fires
    // merely because a surface exists in the feed (codex P2). Only provably
    // pure titles are evaluated — see isPureTitle, which recurses so a pure
    // wrapper cannot smuggle an effectful argument. Everything else falls back
    // to the record title.
    if (typeof raw === 'string') return raw.trim();
    if (!isPureTitle(raw)) return '';
    const ctx = { dataModel: (surface.dataModel ?? {}) as Record<string, unknown>, scope: null };
    try {
      return toDisplayString(resolveDynamic(raw, ctx)).trim();
    } catch {
      // Even a pure read can throw on a hostile model; a label is never worth
      // the shell, which resolves every background app's title.
      return '';
    }
  }

  type ChipSurface = {
    surfaceId: string;
    title?: string;
    components?: Record<string, { component?: string; title?: unknown; children?: unknown }>;
    dataModel?: unknown;
  };

  /** The FULL (untruncated) name a micro-app chip stands for. Shared by the
   * label AND the tooltip: the tooltip exists to reveal what truncation hid,
   * so deriving it from a different string defeats it — a header title that
   * differs from the record title showed one thing on the chip and another on
   * hover (codex P2). */
  function chipName(surface: ChipSurface): string {
    if (kindOf(surface.surfaceId) === 'page') return surface.title || '';
    if (kindOf(surface.surfaceId) !== 'micro_app') return '';
    return (headerTitle(surface) || surface.title || '').trim();
  }

  function chipTooltip(surface: ChipSurface): string {
    const name = chipName(surface) || surface.title || '';
    return name ? name + ' — ' + surface.surfaceId : surface.surfaceId;
  }

  function chipLabel(surface: ChipSurface): string {
    const kind = kindOf(surface.surfaceId);
    // Every composed app's id carries the SAME kind segment ("micro_app"),
    // so KIND_LABELS can only ever say "app" — N live apps become N chips
    // reading "app". Its own title is the only thing that distinguishes
    // them. Template kinds keep the curated label: it is shorter and more
    // scannable than their titles, which carry timestamps.
    if (kind === 'micro_app' || kind === 'page') {
      // Header title first (short, authored); the record title from
      // createSurface metadata is the fallback for a headerless surface.
      const name = chipName(surface);
      if (name) return shorten(name);
    }
    return KIND_LABELS[kind] ?? kind ?? surface.surfaceId.slice(-4);
  }

  let route = $state<View>(parseHash());
  let chatChecked = $state(false);

  // An upload belongs to the draft, also while Cards or Updates take the place of Chat.
  let uploads = $state<Upload[]>([]);
  const keepingDraft = $derived(store.connection !== 'refused');
  $effect(() => {
    if (!keepingDraft) return;
    return () => {
      for (const item of uploads) item.controller.abort();
      uploads = [];
    };
  });

  // The list of live surfaces is ONE element: a drawer under the Menu button
  // on a phone, a permanent sidebar on a wide screen. `wide` is the only
  // source for which it is (the stylesheet reads the class it sets, never a
  // media query of its own), so a visible sidebar can never be left inert.
  // From 900px the reading column beside the 240px list is never under 660px.
  // jsdom has no matchMedia: the shell is then the phone one.
  const mq = typeof matchMedia === 'function' ? matchMedia('(min-width: 900px)') : null;
  let wide = $state(mq?.matches === true);
  let drawerOpen = $state(false);
  let menuBtn: HTMLButtonElement | null = $state(null);
  let listEl: HTMLElement | null = $state(null);

  // While the drawer is open the bar and the page are inert, so Tab and a
  // screen reader stay in the list wherever focus was, with no trap to keep.
  const drawerUp = $derived(drawerOpen && !wide);

  async function openDrawer() {
    drawerOpen = true;
    await tick(); // the list is inert until then
    listEl?.querySelector<HTMLElement>('a[href]')?.focus();
  }

  async function closeDrawer() {
    if (!drawerOpen) return;
    drawerOpen = false;
    // A confirmation armed in the list does not outlive the list being seen.
    clearTimeout(closeAllTimer);
    closeAllArmed = false;
    armedIds = [];
    await tick(); // the bar is inert until then
    menuBtn?.focus();
  }

  /** Escape closes the drawer from anywhere: focus may have left the list (its item resolved). */
  function onKeydown(e: KeyboardEvent) {
    if (e.key !== 'Escape' || !drawerUp) return;
    e.preventDefault();
    void closeDrawer();
  }

  // The existing guarded chat read carries the unread count on all three screens. On a direct visit to the chat it comes
  // before the first probe below, which then has nothing left to ask.
  const reading = $derived(store.connection !== 'refused' && (chat.available || route.view === 'chat'));
  $effect(() => {
    if (!reading) return;
    untrack(() => chat.open());
    return () => chat.close();
  });

  onMount(() => {
    route = parseHash();
    const onHash = () => {
      route = parseHash();
      void closeDrawer(); // Back, or a link in a card: never leave the list over the new view
    };
    window.addEventListener('hashchange', onHash);
    const onMq = () => {
      wide = mq?.matches === true;
      if (wide) drawerOpen = false;
      // Narrowed: the list is a closed drawer now, and focus must not stay inside something inert.
      else if (listEl?.contains(document.activeElement)) (document.activeElement as HTMLElement).blur();
    };
    mq?.addEventListener?.('change', onMq);
    // The chat's switch is on the server. Asked again when the page is looked at, so turning it on needs no reload.
    const onVisible = () => {
      if (document.visibilityState !== 'hidden' && store.connection !== 'refused') void chat.probe();
    };
    document.addEventListener('visibilitychange', onVisible);
    void transport.connect();
    void chat.probe().finally(() => chatChecked = true);
    const again = setInterval(onVisible, 30000); // until the chat has answered once; then probe() does nothing
    return () => {
      clearInterval(again);
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('hashchange', onHash);
      mq?.removeEventListener?.('change', onMq);
      transport.stop();
    };
  });

  // A page that could not ask at its start (no connection) asks when the card stream opens.
  $effect(() => {
    if (store.connection === 'live' && !chat.answered) void chat.probe();
  });

  // The controls can wrap at larger text sizes. Keep sticky panes below the whole bar.
  function measureBar(node: HTMLElement) {
    if (typeof ResizeObserver === 'undefined') return;
    const bar = node.closest('header')!;
    const update = () => bar.parentElement?.style.setProperty('--bar-h', bar.offsetHeight + 'px');
    update();
    const observer = new ResizeObserver(() => requestAnimationFrame(update));
    observer.observe(bar);
    return { destroy: () => observer.disconnect() };
  }

  const feed = $derived(store.ordered());
  const focused = $derived(route.view === 'surface' ? store.surfaces[route.id] : null);

  // F092.1 §7: several live apps at once is now the normal case — the
  // switcher gives one-tap focus per surface, and close-all sweeps the
  // disposable micro-apps (they are rebuilt, not restored, by design).
  const microApps = $derived(feed.filter((s) => kindOf(s.surfaceId) === 'micro_app'));
  // Everything that is not a composed app: approvals, reviews, findings,
  // questions, monitors, and any kind this shell does not know. These always
  // render in full on the first screen, so an ask is never behind a row.
  const raised = $derived(feed.filter((s) => kindOf(s.surfaceId) !== 'micro_app'));
  // One surface needs no list: the first screen already shows it in full.
  const showingUpdates = $derived(route.view === 'updates');
  const earlier = $derived(route.view === 'chat' ? route.earlier : undefined);
  const hasList = $derived(feed.length > 1 && !showingUpdates && earlier === undefined);
  // Only the live chat reserves space for Details. Earlier needs both its list and its reader.
  let width = $state(0);
  const compact = $derived(width <= 480 && hasList && chat.available && store.connection === 'error');
  const roomy = $derived(wide && earlier === undefined && !showingUpdates && width >= (hasList ? 1430 : 1190));
  const barTitle = $derived(
    !wide && hasList && focused ? chipName(focused) || chipLabel(focused) : '',
  );
  $effect(() => {
    if (!hasList) drawerOpen = false;
  });
  let closingAll = $state(false);
  // Two-tap confirmation, same pattern as the per-app close: this sweeps EVERY
  // live micro-app in one press, and apps are rebuilt, not restored. First tap
  // arms ("sure? close N apps", auto-disarms after 4s); second executes.
  let closeAllArmed = $state(false);
  let closeAllTimer: ReturnType<typeof setTimeout> | undefined;
  // SNAPSHOT taken at arm time (codex P1): the confirmation is for the set
  // the user SAW. An app arriving during the 4s window must not be swept by
  // a confirmation that never showed it, and an app closing on its own must
  // not shift the count under the user's finger.
  let armedIds = $state<string[]>([]);

  function requestCloseAll() {
    if (closingAll) return;
    if (!closeAllArmed) {
      closeAllArmed = true;
      armedIds = microApps.map((s) => s.surfaceId);
      clearTimeout(closeAllTimer);
      closeAllTimer = setTimeout(() => {
        closeAllArmed = false;
        armedIds = [];
      }, 4000);
      return;
    }
    clearTimeout(closeAllTimer);
    closeAllArmed = false;
    void closeAllApps(armedIds);
    armedIds = [];
  }

  async function closeAllApps(ids: string[]) {
    if (closingAll) return;
    closingAll = true;
    try {
      // Only surfaces still live from the CONFIRMED snapshot — sequential on
      // purpose: app.close posts share the server rate limit with everything
      // else, and each close's footer is its own component.
      const live = new Set(microApps.map((s) => s.surfaceId));
      for (const id of ids) {
        if (!live.has(id)) continue; // closed itself during the window
        await transport.postAction(id, 'app.close', 'footer', {});
      }
    } finally {
      closingAll = false;
    }
  }
</script>

<!-- The Atlantic-blue bar runs edge to edge, up under the status bar of an
     installed app, and stays put while the page scrolls. The fixed strip keeps
     navy under the (white) status-bar text; it is the top safe-area inset
     tall, so 0 in a browser tab. -->
<svelte:window onkeydown={onKeydown} bind:innerWidth={width} />

{#snippet places()}
  <nav class="places" aria-label="Companion">
    <a href="#/" class:active={!showingUpdates && route.view !== 'chat'} aria-current={!showingUpdates && route.view !== 'chat' ? 'page' : undefined}>
      Cards{#if (showingUpdates || route.view === 'chat') && !hasList && raised.length > 0}<span class="count" aria-hidden="true"
          >{raised.length}</span
        ><span class="sr">, {raised.length} from Nous</span>{/if}
    </a>
    <a href="#/chat" class:active={route.view === 'chat'} aria-current={route.view === 'chat' ? 'page' : undefined}>
      Chat
    </a>
    <a href="#/updates" class:active={showingUpdates} aria-current={showingUpdates ? 'page' : undefined}>
      Updates{#if chat.unread > 0}<span class="number">{chat.unread > 99 ? '99+' : chat.unread}</span><span class="sr"> unread</span>{/if}
    </a>
  </nav>
{/snippet}

{#snippet card(id: string)}
  {@const surface = store.find(id)}
  {#if surface}
    <section class="surface linked" data-theme={surface.theme || null} aria-label={chipName(surface) || surface.title || chipLabel(surface)}>
      {#if kindOf(id) !== 'page'}
      <a
        class="permalink"
        href={'#/s/' + encodeURIComponent(id)}
        aria-label={'Open ' + (chipName(surface) || chipLabel(surface)) + ' on its own'}>Open</a
      >
      {/if}
      <Renderer surfaceId={id} componentId="root" />
      <CardWork surfaceId={id} />
    </section>
  {/if}
{/snippet}
{#if store.pageNotice}
  <button class="page-notice" onclick={() => store.pageNotice = ''}>{store.pageNotice} Dismiss</button>
{/if}
<div class="status-fill" aria-hidden="true"></div>
<div class="app" class:wide class:reading-updates={showingUpdates} class:with-list={wide && hasList}>
  <header class="rail" class:compact inert={drawerUp ? true : undefined}>
    <div class="rail-inner" use:measureBar>
      {#if hasList && !wide}
        <button
          class="menu"
          bind:this={menuBtn}
          aria-label={raised.length > 0 ? `Menu, ${raised.length} from Nous` : 'Menu'}
          aria-expanded={drawerOpen}
          aria-controls="surface-list"
          onclick={openDrawer}
        >
          Menu{#if raised.length > 0}<span class="count" aria-hidden="true">{raised.length}</span>{/if}
        </button>
      {/if}
      {#if barTitle && !chat.available}
        <span class="bar-title" class:kind={focused && !chipName(focused)}>{barTitle}</span>
      {:else if chat.available && !wide}
        {@render places()}
      {:else}
        <a class="brand" href="#/">Nous <span>Companion</span></a>
        {#if chat.available}{@render places()}{/if}
      {/if}
      <span class="conn {store.connection}">{store.connection === 'error' ? 'offline' : store.connection}</span>
      <Appearance />
    </div>
  </header>

  {#if hasList}
    {#if drawerOpen && !wide}
      <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
      <div class="scrim" aria-hidden="true" onclick={closeDrawer}></div>
    {/if}
    <nav
      id="surface-list"
      class="switcher"
      class:open={drawerOpen}
      aria-label="live surfaces"
      inert={!wide && !drawerOpen ? true : undefined}
      bind:this={listEl}
    >
      <a class="chip" class:active={route.view === 'feed'} href="#/" onclick={closeDrawer}>Home</a>
      {#if raised.length > 0}
        <p class="group">From Nous</p>
        {#each raised as surface (surface.surfaceId)}
          <a
            class="chip kind"
            class:active={route.view === 'surface' && route.id === surface.surfaceId}
            href={'#/s/' + encodeURIComponent(surface.surfaceId)}
            title={chipTooltip(surface)}
            onclick={closeDrawer}
          >
            {chipLabel(surface)}
            <CardWork surfaceId={surface.surfaceId} row />
          </a>
        {/each}
      {/if}
      {#if microApps.length > 0}
        <p class="group">Apps</p>
        {#each microApps as surface (surface.surfaceId)}
          <a
            class="chip"
            class:kind={!chipName(surface)}
            class:active={route.view === 'surface' && route.id === surface.surfaceId}
            href={'#/s/' + encodeURIComponent(surface.surfaceId)}
            title={chipTooltip(surface)}
            onclick={closeDrawer}
          >
            {chipLabel(surface)}
            <CardWork surfaceId={surface.surfaceId} row />
          </a>
        {/each}
      {/if}
      {#if microApps.length >= 2}
        <button
          class="chip close-all kind"
          class:armed={closeAllArmed}
          disabled={closingAll || store.connection !== 'live'}
          onclick={requestCloseAll}
        >
          {closingAll
            ? 'closing…'
            : closeAllArmed
              ? `sure? close ${armedIds.length} apps`
              : `close all apps (${microApps.length})`}
        </button>
      {/if}
    </nav>
  {/if}

  <div class="shell" class:opened={route.view === 'surface'} class:chatting={route.view === 'chat' || showingUpdates} class:roomy class:history={earlier !== undefined || showingUpdates} inert={drawerUp ? true : undefined}>
    <InstallPrompt />

    <main>
      {#if store.skipped > 0}
        <p class="skipped" role="status">{store.skipped === 1 ? '1 card' : `${store.skipped} cards`} could not be loaded.</p>
      {/if}
      {#if store.connection === 'refused'}
        <p class="empty" role="status">
          Nous refused this page. Open the companion through your login page.
        </p>
        <button type="button" class="again" onclick={() => location.reload()}>Try again</button>
      {:else if route.view === 'chat'}
        <Chat {card} {roomy} {earlier} bind:uploads />
      {:else if route.view === 'updates'}
        <Updates id={route.id} {wide} listReady={chat.available || chatChecked} />
      {:else if route.view === 'surface'}
        {#if focused}
          <section class="surface" data-theme={focused.theme || null} aria-label={focused.surfaceId}>
            {#key focused.surfaceId}
              <Renderer surfaceId={focused.surfaceId} componentId="root" />
              <CardWork surfaceId={focused.surfaceId} />
            {/key}
          </section>
        {:else}
          <p class="empty">
            Surface not found — it may have resolved or expired.
            <a href="#/">Back to feed</a>
          </p>
        {/if}
      {:else if feed.length === 0}
        <p class="empty">
          Nothing needs you right now. Surfaces Nous pushes — escalations,
          action reviews, triage — appear here.
        </p>
      {:else}
        <!-- With a list, the composed apps are rows below; a lone surface is
             shown in full whatever it is. -->
        {#each hasList ? raised : feed as surface (surface.surfaceId)}
          {@render card(surface.surfaceId)}
        {/each}
        {#if hasList && microApps.length > 0}
          <section class="apps" aria-labelledby="apps-heading">
            <h2 id="apps-heading">Apps</h2>
            <ul>
              {#each microApps as surface (surface.surfaceId)}
                <li>
                  <a class="app-row" href={'#/s/' + encodeURIComponent(surface.surfaceId)}>
                    <span class="app-name">{chipName(surface) || chipLabel(surface)}</span>
                    <CardWork surfaceId={surface.surfaceId} row />
                    <span class="app-open">Open</span>
                  </a>
                </li>
              {/each}
            </ul>
          </section>
        {/if}
      {/if}
    </main>
  </div>
</div>

<style>
  .page-notice {
    position: fixed;
    inset: auto 16px max(16px, env(safe-area-inset-bottom));
    z-index: 110;
    margin: auto;
    max-width: 460px;
    background: var(--surface);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 14px;
    box-shadow: var(--card-shadow);
  }
  /* The bar: chrome outside every surface, so it reads the paper :root's
     chrome tokens (--rail*) and never a theme. black-translucent +
     viewport-fit=cover extends an installed app's viewport UNDER the status
     bar / notch / Dynamic Island, so the bar takes the top inset (env() is 0
     in a browser tab) and its navy fills the space behind the status text.
     Left/right insets cover landscape notches. */
  .app {
    /* Resolve the fixed working bar palette here, outside per-card themes. */
    --mine: var(--rail-ink);
    --work-bg: var(--rail);
    --work-text: var(--rail-focus);
    --work-step: var(--rail-ink);
    --work-plate: var(--rail-lift);
    --bar-h: calc(3.5rem + env(safe-area-inset-top));
  }
  .rail {
    position: sticky;
    top: 0;
    z-index: 20;
    box-sizing: border-box;
    min-height: calc(3.5rem + env(safe-area-inset-top));
    display: flex;
    align-items: center;
    background: var(--rail);
    color: var(--rail-ink);
    padding: env(safe-area-inset-top) calc(1rem + env(safe-area-inset-right)) 0
      calc(1rem + env(safe-area-inset-left));
  }
  @media (max-height: 480px) {
    .rail {
      position: static;
    }
  }
  .status-fill {
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    height: env(safe-area-inset-top);
    background: var(--rail);
    z-index: 10;
    pointer-events: none;
  }
  .rail-inner {
    position: relative;
    z-index: 1;
    flex-wrap: wrap;
    flex: 1;
    min-width: 0;
    max-width: 688px; /* the shell's 720px less its padding: the brand lines up with the cards */
    margin: 0 auto;
    display: flex;
    align-items: center;
    gap: 0.75rem;
  }
  /* Keep both ends of the bar fixed as the page and card list change. */
  .app.wide .rail-inner {
    max-width: none;
  }
  .shell {
    max-width: 720px;
    margin: 0 auto;
    padding: 1rem calc(1rem + env(safe-area-inset-right)) calc(2rem + env(safe-area-inset-bottom))
      calc(1rem + env(safe-area-inset-left));
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }
  .shell.history, .shell.opened { max-width: 1120px; }
  .shell.opened :global(.md > :is(p, ul, ol, blockquote)) { max-width: 640px; }
  /* The two update panes share what remains below the bar, even when the links wrap. */
  .reading-updates { display: flex; flex-direction: column; height: 100dvh; }
  .reading-updates .rail { flex: none; }
  .reading-updates .shell, .reading-updates main { width: 100%; flex: 1; min-height: 0; }
  .shell.chatting {
    padding-bottom: 0; /* the field stands at the very end and keeps the safe area itself */
  }
  /* Always room at the right for Nous's browser, so that nothing moves when it opens. */
  .shell.chatting.roomy {
    margin-right: max(calc((100% - 720px) / 2), 452px);
  }
  /* Wide, with a list: the bar across the top, the list down the left. */
  .app.with-list {
    display: grid;
    grid-template-columns: 240px minmax(0, 1fr);
    align-items: start;
  }
  .app.with-list .rail {
    grid-column: 1 / -1;
  }
  .app.with-list .shell {
    width: 100%;
    box-sizing: border-box;
  }
  .brand {
    display: inline-flex;
    align-items: center;
    gap: 0.25em;
    min-height: 44px;
    color: var(--rail-ink);
    text-decoration: none;
    font-weight: 700;
    font-size: 1.2rem;
    letter-spacing: -0.01em;
  }
  :global([data-appearance='dark']) .brand,
  :global([data-appearance='dark']) .bar-title {
    color: var(--rail-focus);
  }
  .brand span {
    color: var(--rail-mute);
    font-weight: 500;
  }
  /* The open surface's name, where the brand was: the phone bar says where you are. */
  .bar-title {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-weight: 700;
    font-size: 1.05rem;
    letter-spacing: -0.01em;
  }
  /* The current place uses the same quiet fill as the current card in the list. */
  .places {
    display: flex;
    min-width: 0;
    flex-wrap: wrap;
    gap: 2px;
  }
  .places a {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    min-height: 44px;
    padding: 0 min(0.85rem, 3.5vw); /* large text on a small phone */
    box-sizing: border-box;
    border-radius: 999px;
    color: var(--rail-ink);
    font-size: 0.875rem;
    font-weight: 500;
    text-decoration: none;
    transition: background var(--transition);
  }
  .number {
    font-variant-numeric: tabular-nums;
    font-weight: 700;
  }
  .app:not(.wide) .rail-inner {
    gap: clamp(0.25rem, 3vw - 0.5rem, 0.75rem);
  }
  .app:not(.wide) .rail {
    --inset: clamp(0.5rem, 4vw - 0.4rem, 1rem);
    padding-inline: calc(var(--inset) + env(safe-area-inset-left)) calc(var(--inset) + env(safe-area-inset-right));
  }
  .app:not(.wide) .places a {
    padding-inline: clamp(0.3rem, 2vw - 0.1rem, 0.85rem);
  }
  .app:not(.wide) .rail-inner:has(.menu, .conn:not(.live)) .places a {
    font-size: clamp(0.8125rem, 3.25vw, 0.875rem);
    min-width: 44px;
    justify-content: center;
    padding-inline: clamp(0.125rem, 5vw - 1.1rem, 0.85rem);
  }
  .app:not(.wide) .conn:not(.live) { padding-inline: 0.25rem; }
  .app:not(.wide) .menu ~ .places ~ .conn.live {
    display: none;
  }
  /* Keep Menu, the connection warning and Appearance on the same row. */
  .app:not(.wide) .rail.compact { --inset: 0.25rem; }
  .app:not(.wide) .compact .rail-inner { gap: 0; }
  .app:not(.wide) .compact .places { gap: clamp(0px, 5vw - 16px, 4px); } /* 320px has no room for one */
  .app:not(.wide) .compact .conn { margin-right: 2px; }
  .app:not(.wide) .rail.compact .rail-inner :is(.menu, .places a, :global(summary)) {
    font-size: 0.75rem;
    min-width: 44px;
    padding-inline: 0.125rem;
    gap: 2px;
  }
  .places a:hover {
    background: var(--rail-lift);
  }
  .places a.active {
    background: var(--tab-active-bg);
    color: var(--text);
    font-weight: 600;
    box-shadow: var(--tab-active-shadow);
  }
  :global([data-theme='nous-dark']) .places a.active {
    background: var(--rail-ink);
    color: var(--rail);
  }
  .places a:focus-visible {
    outline: 2px solid var(--rail-focus);
    outline-offset: 2px;
  }
  .sr {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
  }
  .brand:focus-visible,
  .conn:focus-visible,
  .menu:focus-visible {
    outline: 2px solid var(--rail-focus);
    outline-offset: 2px;
    border-radius: 6px;
  }
  /* The connection state: a word on a light pill, in a status ink when it
     matters (never colour alone: the word is the state). */
  .conn {
    margin-left: auto;
    flex: 0 1 auto; /* on the narrowest phone it gives way to the two places */
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 0.75rem;
    font-weight: 600;
    padding: 0.15rem 0.4rem;
    border-radius: 999px;
    background: var(--rail-ink);
    color: var(--rail);
  }
  .bar-title ~ .conn {
    flex: none; /* a long title gives way, not the state */
  }
  :global([data-appearance='dark']) .conn {
    background: var(--rail-lift);
    color: var(--rail-ink);
  }
  .conn.live {
    color: var(--ok);
  }
  .conn.error,
  .conn.refused,
  .conn.resyncing {
    color: var(--warn);
  }
  :global([data-appearance='dark']) .conn.error,
  :global([data-appearance='dark']) .conn.refused {
    color: var(--crit);
  }
  :global([data-theme='nous-dark']) .rail .conn {
    color: var(--rail);
  }
  /* Menu: a word, with the number of surfaces Nous raised beside it. */
  .menu {
    font: inherit;
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--rail-ink);
    background: var(--rail-lift);
    border: 0;
    border-radius: 999px;
    min-height: 44px;
    padding: 0 0.9rem;
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    cursor: pointer;
    flex: none;
  }
  .app:not(.wide) .menu {
    font-size: 0.8125rem;
    gap: 0.25rem;
    padding-inline: 0.375rem;
  }
  .menu:focus-visible {
    border-radius: 999px;
  }
  .count {
    min-width: 1.25rem;
    height: 1.25rem;
    padding: 0 0.3rem;
    box-sizing: border-box;
    border-radius: 999px;
    background: var(--rail-ink);
    color: var(--rail);
    font-size: 0.6875rem;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    justify-content: center;
  }
  .scrim {
    position: fixed;
    inset: 0;
    background: var(--rail-scrim);
    z-index: 30;
  }
  /* The live surfaces. On a phone: a drawer from the left, over the bar. */
  .switcher {
    position: fixed;
    top: 0;
    bottom: 0;
    left: 0;
    z-index: 40;
    box-sizing: border-box;
    width: min(280px, 85vw);
    padding: calc(1rem + env(safe-area-inset-top)) 0.75rem calc(1rem + env(safe-area-inset-bottom))
      calc(0.75rem + env(safe-area-inset-left));
    background: var(--rail);
    color: var(--rail-ink);
    display: flex;
    flex-direction: column;
    gap: 2px;
    overflow-y: auto;
    overscroll-behavior: contain;
    transform: translateX(-100%);
    visibility: hidden;
    transition:
      transform var(--transition),
      visibility var(--transition);
  }
  .switcher.open {
    transform: none;
    visibility: visible;
  }
  /* Wide: the same list, always there, under the bar. */
  .app.wide .switcher {
    position: sticky;
    top: var(--bar-h);
    z-index: auto;
    width: auto;
    height: calc(100dvh - var(--bar-h));
    padding-top: 1rem;
    transform: none;
    visibility: visible;
    transition: none;
  }
  @media (prefers-reduced-motion: reduce) {
    .switcher {
      transition: none;
    }
  }
  .group {
    margin: 0;
    padding: 0.9rem 0.75rem 0.25rem;
    color: var(--rail-mute);
    font-size: 0.6875rem;
    font-weight: 600;
  }
  /* A list item. A block, so a kind word's first letter can be capitalised
     and a long name is cut with an ellipsis. */
  .chip {
    display: block;
    box-sizing: border-box;
    flex: none;
    width: 100%;
    min-height: 44px;
    padding: 0.75rem;
    font: inherit;
    font-size: 0.875rem;
    font-weight: 500;
    line-height: 1.25rem;
    text-align: left;
    color: var(--rail-ink);
    background: transparent;
    border: 0;
    border-radius: 10px;
    text-decoration: none;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    cursor: pointer;
    transition: background var(--transition);
  }
  /* Only the shell's own kind words ("approval"): an app's name is its author's, "iPhone budget" included. */
  .kind::first-letter {
    text-transform: uppercase;
  }
  .chip:hover {
    background: var(--rail-lift);
  }
  .chip.active {
    background: var(--tab-active-bg);
    color: var(--text);
    font-weight: 600;
    box-shadow: var(--tab-active-shadow);
  }
  .chip:focus-visible {
    outline: 2px solid var(--rail-focus);
    outline-offset: 2px;
  }
  /* Close all sits at the foot of the list, apart from the surfaces. */
  .chip.close-all {
    margin-top: auto;
    color: var(--rail-mute);
  }
  .chip.close-all:hover:not(:disabled) {
    color: var(--rail-ink);
  }
  /* Armed: the light pill, and the words change (never colour alone). */
  .chip.close-all.armed {
    background: var(--rail-ink);
    color: var(--rail);
    font-weight: 600;
  }
  .chip.close-all:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  main {
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }
  .surface {
    position: relative;
    min-width: 0;
  }
  /* A named theme needs its own ground even on a page of its own. */
  .surface.linked,
  .surface[data-theme]:not([data-theme='nous-default']) {
    background: var(--surface);
    padding: 1.1rem;
  }
  /* In the feed a card carries its "Open" (to the focused view) in a strip of
     its own above the content, so the word never sits on the surface's first
     component (an app's header stamp, an ApprovalPanel's border). */
  .surface.linked {
    border: var(--card-border);
    border-radius: var(--radius);
    box-shadow: var(--card-shadow);
    padding-top: 2.75rem;
  }
  .surface.linked:not(:has(> .permalink)) { padding-top: 1.1rem; }
  /* A 44px-tall target across the strip's corner. */
  .permalink {
    position: absolute;
    top: 0;
    right: 0;
    height: 2.75rem;
    padding: 0 1.1rem;
    display: inline-flex;
    align-items: center;
    color: var(--muted);
    text-decoration: none;
    font-size: 0.75rem;
    font-weight: 500;
    line-height: 1.2;
  }
  .permalink:hover {
    color: var(--accent);
    text-decoration: underline;
  }
  /* The composed apps on the first screen: one card of rows, split by rules. */
  .apps {
    background: var(--surface);
    border: var(--card-border);
    border-radius: var(--radius);
    box-shadow: var(--card-shadow);
    padding: 0.9rem 1.1rem 0.35rem;
  }
  .apps h2 {
    margin: 0 0 0.35rem;
    font-size: 0.9375rem;
    font-weight: 600;
    color: var(--text);
  }
  .apps ul {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .apps li + li {
    border-top: 1px solid var(--border);
  }
  .app-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    min-height: 48px;
    color: var(--text);
    text-decoration: none;
  }
  .app-name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-weight: 500;
  }
  .app-open {
    flex: none;
    color: var(--muted);
    font-size: 0.75rem;
    font-weight: 500;
  }
  .app-row:hover .app-open {
    color: var(--accent);
    text-decoration: underline;
  }
  .app-row:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
    border-radius: 6px;
  }
  .skipped {
    margin: 0;
    color: var(--warn);
    font-size: 0.875rem;
    font-weight: 600;
  }
  .empty {
    color: var(--muted);
    text-align: center;
    padding: 3rem 1rem;
  }
  .empty a {
    color: var(--accent);
  }
  .again {
    display: block;
    margin: -1.5rem auto 0;
    min-height: var(--tap-min);
    padding: 0.45rem 1.1rem;
    font: inherit;
    font-weight: 600;
    color: var(--text);
    background: var(--surface);
    border: 1px solid var(--ctl-border);
    border-radius: 999px;
    cursor: pointer;
  }
  .again:hover {
    border-color: var(--accent);
  }
  .again:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
</style>
