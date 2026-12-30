<script lang="ts">
  import type { BackupExecutionReport } from '$lib/types';
  import { formatDateTime } from '$lib/utils/date';

  export let report: BackupExecutionReport | null = null;
  export let status: string;

  const origins = { dump_directory: 'Dump directory', manual: 'Manual source', automatic: 'Automatic Docker root' };
  const dispositions: Record<string, string> = {
    excluded: 'Excluded', unavailable: 'Unavailable', not_selected: 'Not selected',
    under_manual_root: 'Under manual root', under_automatic_root: 'Under automatic root', automatic_root: 'Automatic root',
  };
  $: selection = report?.selection;
  $: userExcluded = selection?.mounts.filter(m => m.reason === 'Excluded by user mount policy').length ?? 0;
  $: systemExcluded = selection?.mounts.filter(m => m.status === 'excluded' && m.reason !== 'Excluded by user mount policy').length ?? 0;
</script>

<section class="bg-bg-surface border border-border rounded-lg p-6 space-y-4" aria-label="Historical file selection">
  <h2 class="text-sm font-medium text-text">Execution report — planned selection</h2>
  {#if report && selection}
    <p class="text-xs text-text-secondary">Recorded {formatDateTime(report.captured_at)} before uploads. This is the historical plan, not current settings and not a guarantee of file readability or restore success.</p>
    <div class="grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
      <div><p class="text-xs text-text-secondary">Selected roots</p><p class="text-lg font-medium text-text">{selection.paths.length}</p></div>
      <div><p class="text-xs text-text-secondary">Additional Docker roots</p><p class="text-lg font-medium text-text">{selection.additional.length}</p></div>
      <div><p class="text-xs text-text-secondary">User-excluded mounts</p><p class="text-lg font-medium text-text">{selection.inventory_status === 'available' ? userExcluded : '—'}</p></div>
      <div><p class="text-xs text-text-secondary">System-excluded mounts</p><p class="text-lg font-medium text-text">{selection.inventory_status === 'available' ? systemExcluded : '—'}</p></div>
      <div><p class="text-xs text-text-secondary">Explicit exclusion patterns</p><p class="text-lg font-medium text-text">{selection.excludes.length}</p></div>
      <div><p class="text-xs text-text-secondary">Selection warnings</p><p class="text-lg font-medium {selection.warnings.length ? 'text-warning' : 'text-text'}">{selection.warnings.length}</p></div>
    </div>
    <p class="text-xs text-text-secondary">Automatic Docker backup: {selection.automatic ? 'On' : 'Off for this run'} · Database refresh: {report.refresh_databases ? 'Requested' : 'Not requested'} · Flash refresh: {report.refresh_flash ? 'Requested' : 'Not requested'}</p>
    {#if selection.warnings.length}
      <div class="rounded border border-warning/30 bg-warning/5 p-3 text-sm text-warning">
        <p class="font-medium mb-1">Selection warnings</p>
        {#each selection.warnings as warning}<p class="break-all">{warning}</p>{/each}
      </div>
    {/if}
    <details open class="rounded-md border border-border-muted p-3">
      <summary class="cursor-pointer text-sm font-medium text-text">Selected roots ({selection.roots.length})</summary>
      <div class="mt-2 space-y-2">
        {#each selection.roots as root}
          <div class="text-xs"><p class="font-mono break-all text-text">{root.path}</p><p class="text-text-secondary">{origins[root.origin]}</p></div>
        {/each}
      </div>
    </details>
    {#if selection.omitted_roots.length}
      <details class="rounded-md border border-border-muted p-3">
        <summary class="cursor-pointer text-sm font-medium text-text">Omitted explicit roots ({selection.omitted_roots.length})</summary>
        {#each selection.omitted_roots as root}
          <div class="mt-2 text-xs"><p class="font-mono break-all text-text">{root.path}</p><p class="text-text-secondary">{root.reason}</p></div>
        {/each}
      </details>
    {/if}
    <details class="rounded-md border border-border-muted p-3">
      <summary class="cursor-pointer text-sm font-medium text-text">Explicit exclusion patterns ({selection.excludes.length})</summary>
      <p class="mt-2 text-xs text-text-secondary">These filters were passed to Restic. Cache tags and exclusion markers are additional runtime rules.</p>
      {#each selection.excludes as pattern}<p class="mt-1 text-xs font-mono break-all text-text">{pattern}</p>{/each}
    </details>
    {#if selection.automatic}
      {#if selection.inventory_status !== 'available'}<p class="text-xs text-warning">Docker inventory: {selection.inventory_status}. Counts are not known.</p>{/if}
      <details class="rounded-md border border-border-muted p-3">
        <summary class="cursor-pointer text-sm font-medium text-text">Docker mount decisions ({selection.mounts.length})</summary>
        <p class="mt-2 text-xs text-text-secondary">A mount under a selected root remains subject to filters and runtime errors. It is not marked as successfully backed up.</p>
        {#each selection.mounts as mount}
          <div class="mt-3 pt-3 border-t border-border-muted text-xs space-y-1">
            <div class="flex flex-wrap justify-between gap-2">
              <span class="font-medium text-text break-all">{mount.volume_name || mount.source || 'Unknown source'}</span>
              <span class="text-text-secondary">{dispositions[mount.disposition] ?? mount.disposition}</span>
            </div>
            <p class="text-text-secondary">{mount.selection_reason}</p>
            {#if mount.arkive_path}<p class="font-mono break-all text-text-secondary">{mount.arkive_path}</p>{/if}
            {#if mount.policy}
              <p class="break-all text-text-secondary">Policy: {mount.policy.excluded ? 'Entire mount excluded' : mount.policy.exclude_patterns.join(', ')}</p>
            {/if}
            {#each mount.consumers as consumer}
              <p class="break-all text-text-secondary">{consumer.container} ({consumer.status}) → {consumer.destination} ({consumer.read_only ? 'ro' : 'rw'})</p>
            {/each}
          </div>
        {/each}
      </details>
      <details class="rounded-md border border-border-muted p-3">
        <summary class="cursor-pointer text-sm font-medium text-text">Recorded mount policies ({selection.mount_policies.length})</summary>
        <p class="mt-2 text-xs text-text-secondary">Includes rules for mounts not present in the discovery inventory.</p>
        {#each selection.mount_policies as policy}
          <div class="mt-2 text-xs"><p class="font-mono break-all text-text">{policy.volume_name || policy.source}</p><p class="text-text-secondary">{policy.excluded ? 'Entire mount excluded' : policy.exclude_patterns.join(', ')}</p></div>
        {/each}
      </details>
    {/if}
  {:else}
    <p class="text-sm text-text-secondary">{status === 'running' ? 'Selection has not been recorded yet.' : 'No recorded selection for this run (older run or execution stopped before planning).'}</p>
  {/if}
</section>
