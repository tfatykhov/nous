<script lang="ts">
  import type {DeliveryRule} from '../../lib/goals';
  let {rule = $bindable(null)}: {rule?: DeliveryRule | null} = $props();
  let prerequisites = $state('');
</script>

<fieldset>
  <legend>Telegram delivery</legend>
  <label><input type="checkbox" checked={rule !== null} onchange={e => {
    prerequisites = '';
    rule = e.currentTarget.checked ? {step_id:'', artifact_path:'', chat_id:'', required_steps:[]} : null;
  }} /> Authorize automatic Telegram delivery</label>
  {#if rule}
    <p>Enable background sends to the owner in settings. The goal finishes when Telegram accepts the kept file and all plan steps and outstanding work are settled.</p>
    <label>Configured Telegram chat ID <input required pattern="-?[1-9][0-9]*" bind:value={rule.chat_id} /></label>
    <label>Delivery step ID <input required pattern="s[1-9][0-9]*" placeholder="s3" bind:value={rule.step_id} /></label>
    <label>Kept artifact path <input required placeholder="tasks/1/out/kept-1-report.pdf" bind:value={rule.artifact_path} /></label>
    <label>Delivery format
      <select value={rule.video ?? 'document'} onchange={e => {
        if (!rule) return;
        const value = e.currentTarget.value;
        if (value === 'video' || value === 'video_with_audio') rule.video = value;
        else delete rule.video;
      }}>
        <option value="document">Original file as a document</option>
        <option value="video">Verified MP4 video</option>
        <option value="video_with_audio">Verified MP4 video with required audio</option>
      </select>
    </label>
    <label>Required step IDs (comma-separated) <input placeholder="s1, s2" bind:value={prerequisites}
      oninput={e => { if (rule) rule.required_steps = e.currentTarget.value.split(',').map(id => id.trim()).filter(Boolean); }} /></label>
  {/if}
</fieldset>
