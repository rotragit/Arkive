import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import type { BackupExecutionReport } from '$lib/types';
import ExecutionSelection from './ExecutionSelection.svelte';

const report: BackupExecutionReport = {
  version: 1, captured_at: '2026-12-25T21:00:00Z', job_name: 'Multi target', job_type: 'full',
  refresh_databases: true, refresh_flash: false, targets: [{ id: 'local' }],
  selection: {
    automatic: true, inventory_status: 'available', paths: ['/data/parent'], additional: [], excludes: ['/data/parent/cache'], warnings: [],
    roots: [{ path: '/data/parent', origin: 'manual' }], omitted_roots: [], watched_rules: [], mount_policies: [],
    mounts: [{
      type: 'bind', source: '/host/app', volume_name: null, arkive_path: '/data/parent', status: 'accessible',
      reason: 'Root readable; contents not verified', path_kind: 'directory', consumers: [],
      disposition: 'under_manual_root', selection_reason: 'Under a selected manual root; filters still apply'
    }],
  },
};

describe('Historical execution selection', () => {
  afterEach(cleanup);
  it('never invents a plan for legacy or early-failure runs', () => {
    render(ExecutionSelection, { report: null, status: 'failed' });
    expect(screen.getByText(/No recorded selection for this run/)).toBeInTheDocument();
  });
  it('shows planned roots and mount decisions without asserting file-level verification', () => {
    render(ExecutionSelection, { report, status: 'success' });
    expect(screen.getAllByText('/data/parent').length).toBeGreaterThan(0);
    expect(screen.getByText('Manual source')).toBeInTheDocument();
    expect(screen.getByText('Under a selected manual root; filters still apply')).toBeInTheDocument();
    expect(screen.getByText(/not a guarantee of file readability/)).toBeInTheDocument();
    expect(screen.getByText('/data/parent/cache')).toBeInTheDocument();
  });
});
