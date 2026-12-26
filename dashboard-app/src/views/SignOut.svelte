<script lang="ts">
  import { apiRequest } from '$lib/api';
  let failed = $state(false);
  async function logout() {
    try {
      await apiRequest('/owner/logout', 'POST');
      location.reload();
    } catch { failed = true; }
  }
</script>

<button type="button" class="min-h-11 px-3 underline" onclick={logout}>{failed ? 'Retry sign out' : 'Sign out'}</button>
