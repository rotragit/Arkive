<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api/client';
  import { formatDateTime } from '$lib/utils/date';

  export let targetId: string;
  type Frequency = 'manual' | 'every_backup' | 'daily' | 'weekly' | 'monthly';
  type Kind = 'sample' | 'structural' | 'full';
  type Policy = Record<Kind, Frequency> & { max_files: number; max_file_bytes: number; max_total_bytes: number };
  type Check = { last_success: string | null; next_due: string | null; state: string; last_attempt?: {status: string; reason?: string | null; kind?: Kind; origin?: string; schedule_eligible?: number | null} | null };
  type State = { policy: Policy; checks: Record<Kind, Check>; busy?: boolean; busy_reason?: string | null };
  const fields: { key: Kind; label: string }[] = [
    { key: 'sample', label: 'Sample restore' },
    { key: 'structural', label: 'Repository structure' },
    { key: 'full', label: 'Full repository data read' },
  ];
  const frequencies: { value: Frequency; label: string }[] = [
    { value: 'manual', label: 'Manual only' }, { value: 'every_backup', label: 'Every backup' },
    { value: 'daily', label: 'Daily' }, { value: 'weekly', label: 'Weekly' }, { value: 'monthly', label: 'Monthly' },
  ];
  let policy: Policy | null = null;
  let checks: State['checks'] | null = null;
  let error = '';
  let saving = false;
  let saved = false;
  let busy = false;
  let busyReason = '';
  const MIB = 1024 * 1024;
  let limitUnit = 'MiB';
  let maxFileLimit: number | undefined;
  let maxTotalLimit: number | undefined;
  function setLimits(value: Policy) {
    const scale = limitUnit === 'MiB' ? MIB : 1;
    maxFileLimit = value.max_file_bytes / scale;
    maxTotalLimit = value.max_total_bytes / scale;
  }
  function toggleUnits() {
    const scale = limitUnit === 'MiB' ? MIB : 1 / MIB;
    if (maxFileLimit !== undefined) maxFileLimit *= scale;
    if (maxTotalLimit !== undefined) maxTotalLimit *= scale;
    limitUnit = limitUnit === 'MiB' ? 'bytes' : 'MiB';
  }
  let starting = false;
  let confirmFull = false;
  $: endpoint = `/targets/${encodeURIComponent(targetId)}/integrity-policy`;

  async function load(refresh = false) {
    try {
      const state = await api.get<State>(endpoint);
      if (!refresh) { policy = state.policy; setLimits(state.policy); }
      checks = state.checks; busy = state.busy === true; busyReason = state.busy_reason || '';
    } catch (e: any) { error = e.message || 'Unable to load policy'; }
  }
  async function save() {
    if (!policy) return;
    saving = true; saved = false; error = '';
    try {
      const scale = limitUnit === 'MiB' ? MIB : 1;
      if (maxFileLimit === undefined || maxTotalLimit === undefined) throw new Error('Enter both sample size limits');
      const max_file_bytes = Math.round(maxFileLimit * scale);
      const max_total_bytes = Math.round(maxTotalLimit * scale);
      if (![max_file_bytes, max_total_bytes].every(n => Number.isInteger(n) && n >= 1 && n <= 256 * MIB)) throw new Error('Sample limits must be between 1 byte and 256 MiB');
      const state = await api.put<State>(endpoint, { ...policy, max_file_bytes, max_total_bytes });
      policy = state.policy; setLimits(state.policy); checks = state.checks; saved = true;
    } catch (e: any) { error = e.message || 'Unable to save policy'; }
    finally { saving = false; }
  }
  async function verifyRepository(kind: 'structural' | 'full') {
    starting = true; error = ''; confirmFull = false;
    try {
      await api.post(`/targets/${encodeURIComponent(targetId)}/verify-repository`, { kind });
      busy = true;
      await load(true);
    } catch (e: any) { error = e.message || 'Unable to start verification'; }
    finally { starting = false; }
  }
  onMount(() => {
    void load();
    const timer = setInterval(() => { if (!saving && policy) void load(true); }, 5000);
    return () => clearInterval(timer);
  });
</script>

<details class="mt-3 border-t border-border pt-3">
  <summary class="text-sm font-medium cursor-pointer">Integrity verification policy</summary>
  <p class="text-xs text-text-secondary my-2">Snapshot metadata is checked after every backup. A sample restore is not a full restore. Full repository reads can consume substantial bandwidth and time. Daily, weekly and monthly mean 1, 7 and 30 elapsed UTC days.</p>
  {#if error}<p class="text-sm text-danger" role="alert">{error}</p>{/if}
  {#if policy}
    <form class="space-y-3" on:submit|preventDefault={save}>
      <div class="text-sm">Snapshot metadata <span class="text-text-secondary">— Every backup (required)</span></div>
      {#each fields as field}
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <label class="text-sm">{field.label}
            <select class="input w-full" bind:value={policy[field.key]} disabled={saving}>
              {#each frequencies as frequency}<option value={frequency.value}>{frequency.label}</option>{/each}
            </select>
          </label>
          {#if checks}
            <div class="text-xs text-text-secondary self-end">
              Last successful (scheduling): {checks[field.key].last_success ? formatDateTime(checks[field.key].last_success!) : 'Never verified'}
              {#if checks[field.key].last_attempt}<div>Last attempt: {checks[field.key].last_attempt?.status.replaceAll('_', ' ')} {checks[field.key].last_attempt?.kind === 'full' && field.key === 'structural' ? '(full read)' : ''} {checks[field.key].last_attempt?.reason || ''}</div>{/if}
              {#if field.key === 'sample' && checks[field.key].last_attempt?.origin === 'manual' && checks[field.key].last_attempt?.schedule_eligible !== 1}<div>Manual attempt does not advance the periodic deadline.</div>{/if}
              <div class:text-warning={checks[field.key].state === 'due'}>Next: {checks[field.key].state === 'disabled' ? 'Manual only' : checks[field.key].state === 'due' ? 'Due now' : checks[field.key].next_due ? formatDateTime(checks[field.key].next_due!) : 'Next backup'}</div>
            </div>
          {/if}
        </div>
      {/each}
      <button type="button" class="btn-secondary text-xs" disabled={saving} on:click={toggleUnits}>Show sample limits in {limitUnit === 'MiB' ? 'bytes' : 'MiB'}</button>
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
        <label class="text-xs">Maximum sample files <input class="input w-full" type="number" min="1" max="20" required bind:value={policy.max_files} disabled={saving} /></label>
        <label class="text-xs">Maximum file size ({limitUnit}) <input class="input w-full" type="number" min={limitUnit === 'MiB' ? 1 / MIB : 1} max={limitUnit === 'MiB' ? 256 : 256 * MIB} step={limitUnit === 'MiB' ? 'any' : 1} required bind:value={maxFileLimit} disabled={saving} /></label>
        <label class="text-xs">Maximum total size ({limitUnit}) <input class="input w-full" type="number" min={limitUnit === 'MiB' ? 1 / MIB : 1} max={limitUnit === 'MiB' ? 256 : 256 * MIB} step={limitUnit === 'MiB' ? 'any' : 1} required bind:value={maxTotalLimit} disabled={saving} /></label>
      </div>
      <button class="btn-primary text-xs" type="submit" disabled={saving}>{saving ? 'Saving…' : 'Save verification policy'}</button>
      {#if saved}<span class="text-xs text-success" role="status">Policy saved</span>{/if}
    </form>
    <div class="flex flex-wrap gap-2 mt-3">
      <button class="btn-secondary text-xs" disabled={busy || starting} on:click={() => verifyRepository('structural')}>Check repository structure</button>
      <button class="btn-secondary text-xs" disabled={busy || starting} on:click={() => confirmFull = true}>Read all repository data</button>
    </div>
    {#if confirmFull}
      <div class="border border-border rounded p-2 mt-2 text-sm" role="group" aria-label="Confirm full repository read">
        <p>This reads all repository data and may take hours or use substantial network bandwidth.</p>
        <button class="btn-primary text-xs" disabled={busy || starting} on:click={() => verifyRepository('full')}>Start full read</button>
        <button class="btn-secondary text-xs" on:click={() => confirmFull = false}>Cancel</button>
      </div>
    {/if}
    {#if busy}<p class="text-xs text-text-secondary" role="status">{busyReason || 'Backup, restore or verification in progress.'}</p>{/if}
  {/if}
</details>
