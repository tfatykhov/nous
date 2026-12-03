<script lang="ts">
  import { Button } from '../../lib/ui/button';
  import type { FileOperation, McpServer } from '../../lib/integrations';

  let { server, disabled, save }: {
    server: McpServer;
    disabled: boolean;
    save: (operations: FileOperation[], revision: string) => Promise<boolean>;
  } = $props();

  let draft = $state<{ original: string | null; revision: string; name: string; tool: string; args: string } | null>(null);
  let error = $state('');
  const slot = '{{file_base64}}';

  function edit(op?: FileOperation) {
    draft = {original: op?.name ?? null, revision: server.file_operations_revision,
      name: op?.name ?? '', tool: op?.tool ?? '', args: JSON.stringify(op?.arguments ?? {file: slot}, null, 2)};
    error = '';
  }

  async function submit(remove = false) {
    if (!draft || disabled) return;
    if (draft.revision !== server.file_operations_revision) {
      error = 'The saved operations changed. Cancel and reopen the operation to review the new version.';
      return;
    }
    const ops = server.file_operations.filter(op => op.name !== draft!.original);
    if (!remove) {
      if (ops.some(op => op.name === draft!.name)) {
        error = 'That operation name is already in use.';
        return;
      }
      let args;
      try { args = JSON.parse(draft.args); } catch { error = 'Enter valid JSON for the fixed arguments.'; return; }
      if (!args || typeof args !== 'object' || Array.isArray(args)) { error = 'Enter a JSON object for the fixed arguments.'; return; }
      ops.push({name: draft.name, tool: draft.tool, arguments: args});
    }
    if (await save(ops, draft.revision)) draft = null;
  }
</script>

<section aria-label="Named file operations" class="mt-4">
  <h3>Named file operations</h3>
  <p class="text-sm">Grant an operation to let a member send one assigned file. The service tool can stay denied. Editing the operation requires a new goal grant.</p>
  {#if server.file_operations.length && server.team_artifact_max_bytes === 0}
    <p class="text-sm">Set a team file request limit above zero to enable transfers.</p>
  {/if}
  {#each server.file_operations as op (op.name)}
    {@const status = server.file_operation_status.find(item => item.name === op.name)}
    <div class="mt-2 flex flex-wrap items-center gap-2">
      <strong>{op.name}</strong> <code>{op.tool}</code>
      {#if status?.reason}<span>{status.reason}</span>{/if}
      <Button size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={disabled || !!draft}
        onclick={() => edit(op)}>Edit {op.name}</Button>
    </div>
  {/each}
  {#if !draft}
    <Button size="sm" variant="outline" class="mt-2 max-md:min-h-11 max-md:px-4" disabled={disabled || !server.tools.length}
      onclick={() => edit()}>Add file operation</Button>
  {:else}
    <form class="mt-2 grid gap-2" onsubmit={(event) => {event.preventDefault(); void submit();}}>
      <label>Operation name
        <input required pattern={'[a-z][a-z0-9_]{0,19}'} maxlength="20" bind:value={draft.name} disabled={disabled} />
      </label>
      <label>Service tool
        <select required bind:value={draft.tool} disabled={disabled}>
          <option value="">Choose a tool</option>
          {#each server.tools as tool}<option value={tool.tool}>{tool.tool}</option>{/each}
        </select>
      </label>
      <label>Fixed arguments (JSON)
        <textarea rows="6" required bind:value={draft.args} disabled={disabled} class="block w-full font-mono"></textarea>
      </label>
      <p class="text-sm">Include <code>{slot}</code> once in a string value. Keep the destination and all options fixed. Store credentials in the service connection.</p>
      {#if error}<p role="alert">{error}</p>{/if}
      <div class="flex flex-wrap gap-2">
        <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={disabled}>Save file operation</Button>
        {#if draft.original !== null}
          <Button type="button" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={disabled}
            onclick={() => void submit(true)}>Remove file operation</Button>
        {/if}
        <Button type="button" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={disabled}
          onclick={() => {draft = null;}}>Cancel</Button>
      </div>
    </form>
  {/if}
</section>
