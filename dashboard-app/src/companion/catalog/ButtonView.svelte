<script lang="ts">
  // Basic catalog Button. Checks failing => disabled (spec). Agent-event
  // actions resolve their context bindings against the CURRENT data model at
  // click time and POST through the transport; a rejection paints inline and
  // the surface stays interactive (never a silent no-op).
  import { getContext, setContext } from 'svelte';
  import Renderer from '../Renderer.svelte';
  import { store } from '../store.svelte';
  import { transport } from '../transport';
  import { flexGrow, resolveDynamic, runChecks, callFunction, type CheckRule } from '../functions';
  import type { Scope } from '../pointer';
  import type { A2uiComponent } from '../store.svelte';

  let {
    surfaceId,
    comp,
    scope = null,
    depth = 0,
    ancestors = [],
  }: {
    surfaceId: string;
    comp: A2uiComponent;
    scope?: Scope | null;
    depth?: number;
    ancestors?: readonly string[];
  } = $props();

  const pageAnswer = getContext<(id: string, nonce: string) => Promise<void>>('pageAnswer');
  setContext('inButton', true); // MarkdownInline draws no link in the label

  let busy = $state(false);
  let error = $state('');
  // Success feedback: a press that worked must look different from a press
  // that did nothing. The server's message ("✓ Resolved — …") is shown
  // inline under the button.
  let notice = $state('');
  // Siblings share a parent (ancestors ends with this button's own id), and
  // in a template, a scope. Only the latest successful press in the group
  // keeps its notice visible.
  const noticeGroup = $derived(`${surfaceId}|${ancestors.at(-2) ?? ''}|${scope?.base ?? ''}`);

  const ctx = $derived({ dataModel: store.surfaces[surfaceId]?.dataModel ?? {}, scope });
  const failures = $derived(runChecks(comp.checks as CheckRule[] | undefined, ctx));
  const variant = $derived(typeof comp.variant === 'string' ? comp.variant : 'default');

  async function onClick(event: MouseEvent & { currentTarget: HTMLButtonElement }) {
    error = store.justMoved();
    notice = '';
    if (error) return;
    const action = comp.action as
      | { event?: { name: string; context?: Record<string, unknown> }; functionCall?: { call: string; args?: Record<string, unknown> } }
      | undefined;
    if (!action) return;
    if (action.functionCall) {
      try {
        callFunction(action.functionCall.call, action.functionCall.args ?? {}, { ...ctx, press: true });
      } catch {
        error = 'action failed';
      }
      return;
    }
    if (store.activity[surfaceId]) return;
    if (!action.event) return;
    const resolved: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(action.event.context ?? {})) {
      resolved[key] = resolveDynamic(value, ctx);
    }
    busy = true;
    const id = surfaceId; // the prop moves on if another card opens during the wait
    const token = store.beginActivity(id, 'send', comp.id, event.currentTarget.textContent?.trim());
    let problem = '';
    try {
      const alternative = action.event.name === 'approval.choose' && resolved.optionId === 'card'
        && typeof ctx.dataModel.pageAlternative === 'boolean';
      if (alternative && ctx.dataModel.pageAlternative && pageAnswer) {
        try {
          await pageAnswer(id, store.surfaces[id].nonce);
        } catch (e) {
          error = e instanceof Error ? e.message : 'The chat could not take this answer.';
        }
        return;
      }
      const result = await transport.postAction(id, action.event.name, comp.id, resolved);
      if (alternative && result.ok) store.pageNotice = 'Noted. Nous will not open this page.';
      if (surfaceId !== id || store.activity[id]?.token !== token) return;
      if (result.ok) {
        // The response confirms the press. The card tracks its own updates.
        notice = result.message || 'Done';
        store.noticeOwner[noticeGroup] = comp.id;
      } else if (store.visibleActivity(id, Date.now())) {
        problem = result.message || 'The action failed.';
      } else {
        error = result.message || 'action failed';
      }
    } finally {
      store.endActivityIf(id, token, false, problem);
      busy = false;
    }
  }
</script>

<span class="wrap" style:flex-grow={flexGrow(comp.weight)}>
  <button
    class="btn {variant}"
    disabled={busy || store.activity[surfaceId] !== undefined || failures.length > 0}
    title={failures[0]?.message ?? null}
    onclick={onClick}
  >
    {#if typeof comp.child === 'string'}
      <Renderer {surfaceId} componentId={comp.child} {scope} {depth} {ancestors} />
    {/if}
  </button>
  {#if error}
    <span class="err" role="alert">{error}</span>
  {:else if notice && store.noticeOwner[noticeGroup] === comp.id}
    <span class="ok" role="status">{notice}</span>
  {/if}
</span>

<style>
  .wrap {
    display: inline-flex;
    flex-direction: column;
    gap: 0.2rem;
  }
  .btn {
    font: inherit;
    color: var(--text);
    background: var(--ctl-bg);
    border: 1px solid var(--ctl-border);
    border-radius: var(--ctl-radius);
    padding: 0.45rem 0.9rem;
    min-height: var(--tap-min);
    cursor: pointer;
    transition: var(--transition);
  }
  .btn:hover:not(:disabled) {
    border-color: var(--accent);
  }
  .btn:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  .btn:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .btn.primary {
    background: var(--accent);
    border-color: var(--accent);
    color: var(--on-accent);
  }
  .btn.primary:hover:not(:disabled) {
    background: var(--accent-dim);
  }
  .btn.borderless {
    background: none;
    border-color: transparent;
    color: var(--muted);
  }
  .btn.borderless:hover:not(:disabled) {
    color: var(--text);
  }
  .err {
    color: var(--crit);
    font-size: 0.8rem;
  }
  .ok {
    color: var(--ok, var(--accent));
    font-size: 0.8rem;
  }
</style>
