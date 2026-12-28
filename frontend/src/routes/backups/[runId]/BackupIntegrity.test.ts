import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import BackupIntegrity from './BackupIntegrity.svelte';
import { api } from '$lib/api/client';
vi.mock('$lib/api/client', () => ({ api: { post: vi.fn().mockResolvedValue({status: 'started'}) } }));
const target = { id: 1, target_id: 'local', status: 'success', snapshot_id: 'abcdef12' };

describe('Backup integrity', () => {
  afterEach(() => { cleanup(); vi.clearAllMocks(); });
  it('marks legacy evidence unknown and disables verification while busy', () => {
    render(BackupIntegrity, { runId: 'r', targets: [target], busy: true, refresh: vi.fn() });
    expect(screen.getByText('Historical policy unavailable.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Verify snapshot' })).toBeDisabled();
  });
  it('sends recorded target and snapshot, not a repository path', async () => {
    render(BackupIntegrity, { runId: 'r', targets: [target], refresh: vi.fn() });
    await fireEvent.click(screen.getByRole('button', { name: 'Verify snapshot' }));
    expect(api.post).toHaveBeenCalledWith('/jobs/runs/r/verify', {target_id: 'local', snapshot_id: 'abcdef12'});
  });
  it('uses the frozen prior verification rather than the current snapshot', () => {
    const priorSnapshot = 'a'.repeat(64);
    const attempt = {
      id: 'check-1', kind: 'sample', origin: 'automatic', status: 'not_due',
      started_at: '2026-12-27T13:00:00Z', duration_seconds: 0.007,
      evidence: { session_id: 'session-1', decision: {
        evaluated_at: '2026-12-27T13:00:00Z', frequency: 'weekly',
        previous_success: {kind: 'sample', origin: 'manual', completed_at: '2026-12-26T12:00:00Z', snapshot_id: priorSnapshot, run_id: 'old-run'},
        next_due: '2027-01-02T12:00:00Z',
      } },
    };
    render(BackupIntegrity, { runId: 'r', targets: [{...target, integrity_attempts: [attempt]}], refresh: vi.fn() });
    expect(screen.getByText('Not due')).toBeInTheDocument();
    expect(screen.getByText(`Previously verified snapshot: ${priorSnapshot}`)).toBeInTheDocument();
    expect(screen.getByText(/Last successful verification:/)).toBeInTheDocument();
    expect(screen.getByText(/Next verification due:/)).toBeInTheDocument();
    expect(screen.getByText(/Verification checks \(1\) · 1 recorded session/)).toBeInTheDocument();
    expect(screen.getByText('Previous backup report')).toHaveAttribute('href', '/backups/old-run');
  });
  it('does not fabricate missing historical scheduling evidence', () => {
    const attempt = {id: 'legacy', kind: 'sample', origin: 'automatic', status: 'not_due', started_at: '2026-12-26T12:00:00Z', evidence: {}};
    render(BackupIntegrity, { runId: 'r', targets: [{...target, integrity_attempts: [attempt]}], refresh: vi.fn() });
    expect(screen.getByText('Historical scheduling evidence unavailable.')).toBeInTheDocument();
    expect(screen.getByText(/1 legacy check without session ID/)).toBeInTheDocument();
  });

});
