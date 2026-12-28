<script lang="ts">
  import { api } from '$lib/api/client';
  import { formatDateTime } from '$lib/utils/date';
  import { formatBytes, formatDuration } from '$lib/utils/format';
  export let runId: string;
  export let targets: any[];
  export let historicalTargets: any[] = [];
  export let busy = false;
  export let busyReason = '';
  export let refresh: () => void;
  let starting = false;
  let error = '';
  let copyMessage = '';
  const labels: Record<string, string> = { metadata: 'Snapshot metadata', sample: 'Sample restore', structural: 'Repository structure', full: 'Full repository data read' };
  const statuses: Record<string, string> = { passed: 'Passed', failed: 'Failed', incomplete: 'Incomplete', not_due: 'Not due', satisfied_by_full: 'Satisfied by full check', disabled: 'Disabled (manual only)', running: 'Running', snapshot_unavailable: 'Snapshot unavailable' };
  const frequencyLabels: Record<string, string> = { manual: 'Manual only', every_backup: 'Every backup', daily: 'Daily', weekly: 'Weekly', monthly: 'Monthly' };
  $: eligible = targets.filter(t => t.snapshot_id && ['success', 'partial'].includes(t.status));
  $: automatic = targets.flatMap(t => (t.integrity_attempts || []).filter((a: any) => a.origin === 'automatic'));
  $: summary = automatic.some(a => a.status === 'running') ? 'Running' : automatic.some(a => ['failed', 'incomplete', 'snapshot_unavailable'].includes(a.status)) ? 'Problems detected' : automatic.length ? 'Completed according to policy' : 'No automatic verification evidence available';
  function latestManualChecks(attempts: any[]) {
    const manual = attempts.filter(a => a.origin === 'manual');
    const session = manual[0]?.evidence?.session_id;
    return session ? manual.filter(a => a.evidence?.session_id === session) : manual.slice(0, 1);
  }
  function sessionSummary(attempts: any[]) {
    const known = new Set(attempts.map(a => a.evidence?.session_id).filter(Boolean)).size;
    const unknown = attempts.filter(a => !a.evidence?.session_id).length;
    return `${known} recorded ${known === 1 ? 'session' : 'sessions'}${unknown ? ` · ${unknown} legacy ${unknown === 1 ? 'check' : 'checks'} without session ID` : ''}`;
  }
  async function copyHash(hash: string) {
    try {
      await navigator.clipboard.writeText(hash);
      copyMessage = 'SHA-256 copied';
    } catch { copyMessage = 'Copy unavailable; select the hash text manually.'; }
  }
  async function verify(target?: any) {
    starting = true; error = '';
    try {
      await api.post(`/jobs/runs/${encodeURIComponent(runId)}/verify`, target ? {
        target_id: target.target_id,
        snapshot_id: target.snapshot_evidence?.snapshot_id || target.snapshot_id,
      } : {});
      refresh();
    } catch (e: any) { error = e.message || 'Unable to start verification'; }
    finally { starting = false; }
  }
</script>

<section class="bg-bg-surface border border-border rounded-lg p-4 space-y-3" aria-label="Backup integrity">
  <div class="flex flex-wrap gap-2 items-center justify-between">
    <h2 class="text-sm font-medium text-text">Backup integrity</h2>
    <button class="btn-primary text-xs" disabled={busy || starting || !eligible.length} on:click={() => verify()}>Verify integrity</button>
  </div>
  <p class="text-sm text-text-secondary">Automatic verification: {summary}</p>
  <p class="text-xs text-text-secondary">Manual verification checks the exact recorded snapshot and restores a bounded sample. It does not read all repository data or change the original backup result. SHA-256 describes recovered bytes, not identity with live source files.</p>
  {#if busy || starting}<p class="text-xs text-text-secondary" role="status">{busyReason || 'A backup, restore or verification is running.'} Verification controls are temporarily unavailable.</p>{/if}
  {#if error}<p class="text-sm text-danger" role="alert">{error}</p>{/if}
  {#if copyMessage}<p class="text-xs" role="status">{copyMessage}</p>{/if}
  {#each targets as target (target.id)}
    {@const policy = historicalTargets.find(t => t.id === target.target_id)?.integrity_policy}
    {@const attempts = target.integrity_attempts || []}
    {@const latestManual = latestManualChecks(attempts)}
    <div class="border border-border rounded-md p-3 space-y-2">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span class="text-sm font-medium">{target.target_name || target.target_id}</span>
        <button class="btn-secondary text-xs" disabled={busy || starting || !eligible.includes(target)} on:click={() => verify(target)}>Verify snapshot</button>
      </div>
      <p class="text-xs font-mono break-all">Snapshot: {target.snapshot_evidence?.snapshot_id || target.snapshot_id || 'Unavailable'}</p>
      {#if policy}
        <p class="text-xs text-text-secondary">Historical policy: {frequencyLabels[policy.sample]} sample · {frequencyLabels[policy.structural]} structure · {frequencyLabels[policy.full]} full read · max {policy.max_files} samples</p>
      {:else}<p class="text-xs text-text-secondary">Historical policy unavailable.</p>{/if}
      {#if latestManual.length}
        <p class="text-xs text-text-secondary">Latest manual {latestManual[0].evidence?.session_id ? 'session' : 'check (legacy)'}: {formatDateTime(latestManual[0].started_at)} · {latestManual.map(a => `${labels[a.kind] || a.kind}: ${statuses[a.status] || a.status}`).join(' · ')}</p>
      {/if}
      {#if !attempts.length}
        <p class="text-xs text-text-secondary">No integrity attempts recorded by this version.</p>
      {:else}
        <details>
          <summary class="text-sm cursor-pointer">Verification checks ({attempts.length}) · {sessionSummary(attempts)}</summary>
          {#each attempts as attempt (attempt.id)}
            {@const decision = attempt.evidence?.decision}
            {@const prior = decision?.previous_success}
            {@const samples = attempt.evidence?.samples || []}
            <div class="border-t border-border py-2 text-xs space-y-1">
              <div class="flex flex-wrap justify-between gap-2">
                <span class="font-medium">{labels[attempt.kind] || attempt.kind} · {attempt.origin}</span>
                <span class:text-danger={['failed', 'snapshot_unavailable'].includes(attempt.status)} class:text-warning={attempt.status === 'incomplete'} class:text-success={attempt.status === 'passed'}>{statuses[attempt.status] || attempt.status}</span>
              </div>
              {#if decision}
                <p>Evaluated at: {formatDateTime(decision.evaluated_at)} · {frequencyLabels[decision.frequency] || decision.frequency}</p>
                <p>Last successful verification: {prior ? formatDateTime(prior.completed_at) : 'None recorded'}</p>
                <p>Next verification due: {decision.next_due ? formatDateTime(decision.next_due) : decision.frequency === 'manual' ? 'Manual only' : 'Next backup'}</p>
                {#if prior}
                  <p>Previous check: {labels[prior.kind] || prior.kind} · {prior.origin}{prior.duration_seconds != null ? ` · ${formatDuration(prior.duration_seconds)}` : ''}</p>
                  {#if prior.snapshot_id}<p class="font-mono break-all">Previously verified snapshot: {prior.snapshot_id}</p>{/if}
                  {#if prior.run_id && prior.run_id !== runId}<a class="underline" href={`/backups/${encodeURIComponent(prior.run_id)}`}>Previous backup report</a>{/if}
                {/if}
              {:else}
                <p>{formatDateTime(attempt.started_at)} {attempt.duration_seconds != null && !['disabled', 'not_due', 'satisfied_by_full'].includes(attempt.status) ? `· ${formatDuration(attempt.duration_seconds)}` : ''}</p>
                {#if ['not_due', 'satisfied_by_full'].includes(attempt.status)}<p>Historical scheduling evidence unavailable.</p>{/if}
              {/if}
              {#if attempt.reason}<p>{attempt.reason}</p>{/if}
              {#if attempt.snapshot_id}<p class="font-mono break-all">{attempt.kind === 'sample' && ['not_due', 'disabled'].includes(attempt.status) ? 'Run snapshot (not sampled)' : 'Snapshot'}: {attempt.snapshot_id}</p>{/if}
              {#if attempt.kind === 'metadata' && attempt.evidence?.observed}
                <p>Planned paths: {attempt.evidence.paths} · Exclusions: {attempt.evidence.excludes}</p>
              {/if}
              {#if attempt.kind === 'sample' && attempt.origin === 'manual' && attempt.evidence?.schedule_eligible === false}<p>Historical sample: does not advance the periodic deadline.</p>{:else if attempt.kind === 'sample' && attempt.origin === 'manual' && attempt.evidence?.schedule_eligible == null}<p>Legacy sample: periodic eligibility was not recorded.</p>{/if}
              {#if samples.length}<p>Recovered: {samples.length} files · {formatBytes(samples.reduce((total: number, sample: any) => total + sample.size_bytes, 0))}</p>{/if}
              {#each samples as sample}
                <p class="break-all">{sample.path} · {formatBytes(sample.size_bytes)}</p>
                <p class="font-mono break-all">SHA-256: {sample.sha256} <button type="button" class="btn-secondary text-xs" on:click={() => copyHash(sample.sha256)}>Copy SHA-256</button></p>
              {/each}
            </div>
          {/each}
        </details>
      {/if}
    </div>
  {/each}
</section>
