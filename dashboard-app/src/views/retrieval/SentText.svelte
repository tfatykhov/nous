<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { apiGet } from '../../lib/api';
  import { fmtUtc } from '../../lib/harness';
  import { routeHref } from '../../lib/router';
  import type { PickerNotes, RetrievalEntry, RetrievalSent } from '../../lib/types/api';
  import CallBlock from '../modelcalls/CallBlock.svelte';

  let { entry }: { entry: Pick<RetrievalEntry, 'id' | 'path'> } = $props();
  const reasons = {
    off: 'Model call text recording is off.',
    not_found: 'No matching model call was found for this retrieval.',
    expired: 'This request is older than the text retention period.',
    private_mail: 'No text was stored. This conversation read private mail, and such requests are not stored.',
    not_recorded: 'Prompt text was not recorded for this call.',
  };
  let data = $state.raw<RetrievalSent>();
  let failed = $state(false);
  let final = $state(false);
  let toolsOpen = $state(false);
  let copied = $state('');
  let highlight = $state('');
  let panel: HTMLElement;

  onMount(() => {
    const controller = new AbortController();
    apiGet<RetrievalSent>('/dashboard/retrieval/' + encodeURIComponent(entry.id) + '/sent', { signal: controller.signal })
      .then((value) => { data = value; })
      .catch(() => { failed = true; });
    return () => controller.abort();
  });

  const sent = $derived(data && 'call' in data ? data : null);
  const memory = $derived(!sent ? [] : sent.result !== null
    ? [{ name: entry.path === 'script' ? 'script_output' : 'recall_deep', text: sent.result,
         tokens_est: Math.floor(sent.result.length / 4) }]
    : sent.sections.filter((s) => s.memory));

  // Plain text messages should read as written. Keep all fields of structured or cut blocks.
  function message(raw: string, response = false) {
    const fallback = { role: response ? 'Response' : 'Message', text: raw };
    try {
      const value = JSON.parse(raw);
      const role = response ? 'Response' : value.role;
      if (typeof role !== 'string') return fallback;
      const content = response ? value : value.content;
      if (!response && Object.keys(value).some((k) => k !== 'role' && k !== 'content')) return { role, text: raw };
      if (typeof content === 'string') return { role, text: content };
      if (Array.isArray(content) && content.every((b) => b?.type === 'text' && typeof b.text === 'string' && Object.keys(b).length === 2)) {
        return { role, text: content.map((b) => b.text).join('') };
      }
      return { role, text: raw };
    } catch {
      return fallback;
    }
  }

  const messages = $derived(sent?.blocks.messages?.map((s) => message(s)) ?? []);
  const tools = $derived(sent?.blocks.tools?.join('\n') ?? '');
  const responses = $derived(sent?.blocks.response?.map((s) => message(s, true)) ?? []);

  function title(name: string) {
    if (name === 'recall_deep') return 'Recall result';
    return name.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function notices(text: string) {
    const warnings = [];
    if (/\[truncated \d+ chars\]/.test(text)) warnings.push('Cut at the storage limit.');
    if (/\[base64 \d+ bytes\]|\[REDACTED_BLOB\]/.test(text)) warnings.push('Attachment replaced.');
    if (/\[REDACTED\b|\[REDACTED_(?!BLOB)/.test(text)) warnings.push('Sensitive text redacted.');
    return warnings.join(' ');
  }

  // The server identifies the exact result in the last tool exchange. In Final text
  // its JSON representation is still intact, including the escaped line breaks.
  function encoded(text: string) {
    return JSON.stringify(text).slice(1, -1);
  }

  const toolStart = $derived.by(() => {
    if (!sent?.result || !messages.length) return -1;
    const last = messages.at(-1)!.text;
    const quoted = JSON.stringify(sent.result);
    const pos = last.indexOf(quoted);
    return pos >= 0 && pos === last.lastIndexOf(quoted) ? pos + 1 : -1;
  });

  type Match = { section: string; start: number; end: number; label: string };
  function locate(note: string, label = ''): Match | null {
    if (!note || notices(note) || (final && sent?.result != null && toolStart < 0)) return null;
    let found: Match | null = null;
    for (const s of memory) {
      if (label && s.name !== 'relevant_facts' && s.name !== 'recall_deep') continue;
      const text = s.text;
      const pos = text.indexOf(note);
      if (pos < 0) continue;
      if (found || pos !== text.lastIndexOf(note)) return null;
      let start = pos;
      let end = pos + note.length;
      if (label) {
        start = text.lastIndexOf('\n', pos - 1) + 1;
        const stop = text.indexOf('\n', end);
        end = stop < 0 ? text.length : stop;
        const line = text.slice(start, end);
        if (notices(line) || !/^(?:\[memory override .*?\] )?- (?:\[.*?\] )?$/.test(text.slice(start, pos))
          || !/^(?: \[.*?\])*(?: \(\d{4}-\d\d-\d\d\))?$/.test(text.slice(pos + note.length, end))) return null;
        if (s.name === 'recall_deep' && !text.slice(0, start).includes('=== Later news ===\n')) return null;
      }
      if (final && sent?.result != null) {
        const offset = (n: number) => toolStart + encoded(text.slice(0, n)).length;
        found = { section: messages.at(-1)!.text, start: offset(start), end: offset(end), label };
      } else {
        const heading = !final && entry.path === 'context' ? text.match(/^## [^\n]+\n/)?.[0].length ?? 0 : 0;
        if (start < heading) return null;
        found = { section: text.slice(heading), start: start - heading, end: end - heading, label };
      }
    }
    return found;
  }

  const additions = $derived.by(() => {
    const lines = new Map<string, Match>();
    function add(note: string, label: string) {
      const match = locate(note, label);
      if (match) lines.set(note, match);
    }
    if (data) {
      for (const group of [data, ...(data.pickers ?? [])]) {
        for (const p of group.dreams ?? []) if (p.mode === 'on') add(p.note, 'through a dream');
        for (const p of group.search ?? []) if (p.mode === 'on') add(p.note, 'through search');
        for (const p of group.forgotten ?? []) if (p.mode === 'on') add(p.note, 'forgotten note');
      }
      for (const p of data.later_news ?? []) if (p.mode === 'on' && !p.present) add(p.news, 'later news');
    }
    return lines;
  });

  export function canJump(snippet: string) {
    return !!locate(snippet);
  }

  const target = $derived(additions.get(highlight) ?? locate(highlight));

  function passages(text: string) {
    const lines = [...additions.values()].filter((m) => m.section === text);
    if (target?.section === text && !lines.some((m) => m.start < target!.end && m.end > target!.start)) {
      lines.push(target);
    }
    return lines.sort((a, b) => a.start - b.start);
  }

  export async function jump(snippet: string) {
    if (!canJump(snippet)) return;
    highlight = snippet;
    await tick();
    const match = panel.querySelector<HTMLElement>('mark[data-target]');
    const section = match?.closest('details');
    if (section) section.open = true;
    match?.focus({ preventScroll: true });
    match?.scrollIntoView?.({ block: 'center' });
  }

  async function copy() {
    if (!sent) return;
    const openSections = panel.querySelectorAll<HTMLDetailsElement>('details.memory-section');
    const text = final ? [
      sent.sections.map((s, i) => (i && sent.sections[i-1].block !== s.block ? '\n\n' : '') + s.text).join(''),
      ...messages.map((m) => m.role + '\n' + m.text),
      ...(toolsOpen && tools ? [tools] : []),
      ...responses.map((m) => m.role + '\n' + m.text),
    ] : memory.filter((_, i) => openSections[i]?.open).map((s) => s.text);
    try {
      await navigator.clipboard.writeText(text.join(final ? '\n\n' : ''));
      copied = 'Copied';
    } catch {
      copied = 'Copy failed';
    }
    setTimeout(() => { copied = ''; }, 1800);
  }
</script>

{#snippet warning(text: string)}
  {@const note = notices(text)}
  {#if note}<span class="notice">{note}</span>{/if}
{/snippet}

{#snippet passage(text: string, inMemory = true)}
  {@const lines = passages(text)}
  <pre class:memory={inMemory}>{#each lines as line, i}{text.slice(i ? lines[i - 1].end : 0, line.start)}<mark
      tabindex="-1" data-target={target && line.start < target.end && line.end > target.start && target.section === text ? 'yes' : undefined}
    >{text.slice(line.start, line.end)}{#if line.label}<span class="badge">{line.label}</span>{/if}</mark>{/each}{text.slice(lines.at(-1)?.end ?? 0)}</pre>
{/snippet}

{#snippet link(note: string, enabled: boolean, added = true)}
  {#if enabled && (added ? additions.has(note) : canJump(note))}
    <button class="note-link" onclick={(event) => { event.preventDefault(); jump(note); }}>{note}</button>
  {:else}
    {note}
  {/if}
{/snippet}

{#snippet notes(group: PickerNotes)}
    {#each group.search ?? [] as fact (fact.fact_id)}
      <p>{@render link(fact.note, fact.mode === 'on')} <strong>{fact.mode === 'shadow'
        ? 'would have been added, through search' : 'added through search'}</strong></p>
    {/each}
    {#each group.dreams ?? [] as dream (dream.fact_id)}
      <details>
        <summary>{@render link(dream.note, dream.mode === 'on')} <strong>{dream.mode === 'shadow'
          ? 'would have been added, through a dream' : 'added through a dream'}</strong></summary>
        <pre>Imagined situation: {dream.situation}</pre>
      </details>
    {/each}
    {#each group.forgotten ?? [] as fact (fact.fact_id)}
      <p>{@render link(fact.note, fact.mode === 'on')} <strong>{fact.mode === 'shadow'
        ? 'would have been added, forgotten note' : 'forgotten'}</strong></p>
    {/each}
{/snippet}

<section bind:this={panel} class="sent" aria-label="What the model got">
  <header>
    <h3>What the model got</h3>
    {#if sent && (final || memory.length)}
      <button class="copy" onclick={copy} aria-live="polite">{copied || 'Copy'}</button>
    {/if}
  </header>
  {#if !final && data?.note_marks?.length}
    <h4>Note age</h4>
    {#each data.note_marks as mark (mark.fact_id)}
      <details>
        <summary>{mark.note} <strong>{mark.mode === 'shadow' ? 'would be marked' : 'may have changed'}</strong></summary>
        <p>Good for {mark.life}, {mark.age} days old</p>
      </details>
    {/each}
  {/if}
  {#if !final && (data?.pickers?.length || data?.dreams?.length || data?.forgotten?.length)}
    <h4>Dreaming</h4>
    {@render notes(data)}
    {#each data.pickers ?? [] as picker}
      <p><strong>{picker.way === 'wide' ? 'Wider memory choice' : 'Usual choice'}</strong>
        · {picker.mode === 'shadow' ? 'Watch only' : 'On'} · {picker.model}
        · {picker.picks} of {picker.candidates} notes · {picker.picker_ms} ms choosing · {picker.elapsed_ms} ms total
        {#if picker.outcome !== 'ok'} · {picker.outcome}{/if}
        {#if picker.unavailable_model} · {picker.unavailable_model} unavailable{/if}
      </p>
      {@render notes(picker)}
    {/each}
  {/if}
  {#if final && additions.size}
    {#each [...additions] as [note, mark]}
      {#if mark.label !== 'later news'}<p>{@render link(note, true)}</p>{/if}
    {/each}
  {/if}
  {#if data?.later_news?.length}
    <h4>Later news</h4>
    {#each data.later_news as pair (pair.news_id)}
      <p><strong>Earlier note</strong> {@render link(pair.old, pair.mode === 'on', false)}<br />
        <strong>Update</strong> {@render link(pair.news, pair.mode === 'on', !pair.present)}
        <strong>{pair.present ? 'already in view' : pair.mode === 'on' ? 'added' : 'would be added'}</strong>
      </p>
    {/each}
  {/if}
  {#if failed}
    <p role="alert">Could not load the stored text.</p>
  {:else if data && 'reason' in data}
    <p>{reasons[data.reason]}</p>
  {:else if sent}
    {@const call = sent.call}
    <div class="meta">
      <span>{title(call.purpose)} · {call.model ?? 'Unknown model'} · {fmtUtc(call.started_at)}
        {#if call.input_total != null} · {call.input_total.toLocaleString('en-US')} tokens{/if}
      </span>
      <a href={routeHref('model-calls', 'c/' + encodeURIComponent(call.id))}>View model call</a>
    </div>
    <div class="switch" role="group" aria-label="Request view">
      <button aria-pressed={!final} onclick={() => { final = false; copied = ''; }}>Memory only</button>
      <button aria-pressed={final} onclick={() => { final = true; copied = ''; }}>Final text</button>
    </div>
    {#if !final}
      {#if entry.path === 'script'}
        <p>The model saw only what the script printed.</p>
      {/if}
      {#each memory as s, i (i)}
        {@const heading = entry.path === 'context' ? s.text.match(/^## ([^\n]+)\n/) : null}
        {@const body = heading ? s.text.slice(heading[0].length) : s.text}
        {@const notes = body.match(/^- /gm)?.length ?? 0}
        <details open class="memory-section">
          <summary><strong>{heading ? heading[1] : title(s.name)}</strong>
            <span class="count">{#if notes}{notes} {notes === 1 ? 'note' : 'notes'} · {/if}~{s.tokens_est.toLocaleString('en-US')} tokens</span>
          </summary>
          {@render warning(s.text)}
          {@render passage(body)}
        </details>
      {:else}
        <p>No memory sections were sent with this request.</p>
      {/each}
    {:else}
      <div class="request">
        {#each sent.sections as s, i (i)}
          {#if !i || sent.sections[i - 1].block !== s.block}<h4>System</h4>{/if}
          {@render warning(s.text)}
          {#if s.memory && sent.result === null}
            {@render passage(s.text)}
          {:else}
            <pre class:memory={s.memory}>{s.text}</pre>
          {/if}
        {/each}
        {#each messages as m, i (i)}
          <h4>{m.role}</h4>
          {@render warning(m.text)}
          {#if i === messages.length - 1 && toolStart >= 0}
            {@render passage(m.text, false)}
          {:else}
            <pre>{m.text}</pre>
          {/if}
        {/each}
        {#if tools}
          {@render warning(tools)}
          <CallBlock callId={call.id} title="Tools" bind:open={toolsOpen}
            block={{ part: 'tools', ord: 0, size_chars: tools.length, body: tools }} />
        {/if}
        {#each responses as m, i (i)}
          <h4>Response</h4>
          {@render warning(m.text)}
          <pre>{m.text}</pre>
        {/each}
      </div>
    {/if}
  {:else}
    <p role="status">Loading stored text…</p>
  {/if}
</section>

<style>
  .sent { overflow-wrap: anywhere; }
  header, .meta, summary { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 0.35rem 0.8rem; }
  header { align-items: center; }
  h3 { font-size: 1.08rem; font-weight: 650; margin: 0; }
  .meta, .count, h4 { color: var(--muted); font-size: 0.78rem; }
  .meta { margin: 0.45rem 0 1rem; line-height: 1.55; }
  a { color: var(--accent-text); }
  button { font: inherit; cursor: pointer; border-radius: var(--radius-sm); padding: 0.35rem 0.75rem; font-size: 0.82rem; color: var(--text); }
  .copy, .switch { border: 1px solid var(--border); }
  .switch { display: inline-flex; padding: 3px; gap: 2px; border-radius: var(--radius-sm); background: var(--bg); margin-bottom: 0.7rem; }
  button[aria-pressed="true"] { background: var(--accent-glow); color: var(--accent-text); font-weight: 600; }
  button:hover, summary:hover { background: var(--surface-hover); }
  summary { cursor: pointer; padding: 0.7rem 0; font-size: 0.88rem; }
  summary strong::before { content: '+'; display: inline-block; width: 1.1rem; color: var(--muted); }
  details[open] summary strong::before { content: '−'; }
  details { border-top: 1px solid var(--border); }
  details pre { padding: 0 0 0.6rem 1.1rem; }
  pre { margin: 0; color: var(--text); font: 0.84rem/1.62 var(--font-mono); white-space: pre-wrap; overflow-wrap: anywhere; }
  h4 { font-weight: 600; margin: 1rem 0 0.45rem; text-transform: uppercase; letter-spacing: 0.05em; }
  .request pre { padding: 0 0.65rem; }
  .request pre.memory { background: var(--accent-glow); border-radius: var(--radius-sm); }
  .notice { display: block; color: var(--warn-text, var(--text)); font-size: 0.8rem; margin-bottom: 0.35rem; }
  .note-link { text-align: left; color: var(--accent-text); text-decoration: underline; overflow-wrap: anywhere; }
  .badge {
    user-select: none; padding: 0.08rem 0.4rem; margin-inline-start: 0.55rem;
    border-radius: var(--radius-sm); background: var(--surface); border: 1px solid var(--accent-dim);
    color: var(--accent-text); font: 600 0.75rem/1.6 var(--font-ui);
  }
  .note-link:focus-visible, mark:focus { outline: 2px solid var(--accent-text); outline-offset: 2px; }
  mark { background: var(--accent-glow); color: var(--accent-text); outline: 1px solid var(--accent-dim); }
</style>
