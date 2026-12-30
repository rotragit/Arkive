import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { api } from '$lib/api/client';
import * as sse from '$lib/stores/sse';
import type { SSEEvent, SSEEventType } from '$lib/types';
import Jobs from './+page.svelte';

const base = { id: 'job-1', name: 'Multi target', type: 'full', enabled: true, schedule: '0 12 1 1 *', next_run: '2027-01-01T11:00:00Z' };
const running = { id: 'run-1', status: 'running', started_at: '2026-12-25T21:00:00Z', completed_at: null, duration_seconds: null };
const finished = { ...running, status: 'success', completed_at: '2026-12-25T21:00:32Z', duration_seconds: 32 };

function subscriptions() {
  const handlers = new Map<SSEEventType, (event: SSEEvent) => void>();
  vi.spyOn(sse, 'subscribe').mockImplementation((type, callback) => {
    handlers.set(type, callback);
    return () => { handlers.delete(type); };
  });
  return {
    handlers,
    emit(type: SSEEventType) { handlers.get(type)?.({ type, data: { run_id: 'run-1' }, timestamp: '2026-12-25T21:00:32Z' }); }
  };
}

describe('Backup Jobs live history', () => {
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it('refreshes on terminal SSE events and links the report with timestamps', async () => {
    const events = subscriptions();
    const list = vi.spyOn(api, 'listJobs').mockResolvedValue({ items: [{ ...base, last_run: running }] });
    const page = render(Jobs);
    expect(await screen.findByRole('button', { name: 'Running...' })).toBeDisabled();
    list.mockResolvedValue({ items: [{ ...base, last_run: finished }] });
    events.emit('backup:completed');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Run Now' })).not.toBeDisabled());
    expect(screen.getByText('32s')).toBeInTheDocument();
    expect(screen.getByText(/Next scheduled run:/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View execution report' })).toHaveAttribute('href', '/backups/run-1');
    page.unmount();
    expect(events.handlers.size).toBe(0);
  });

  it('fetches the actual run after triggering and refreshes a partial result', async () => {
    const events = subscriptions();
    const list = vi.spyOn(api, 'listJobs').mockResolvedValue({ items: [{ ...base, last_run: null }] });
    vi.spyOn(api, 'triggerJob').mockImplementation(async () => {
      list.mockResolvedValue({ items: [{ ...base, last_run: running }] });
      return { run_id: 'run-1', status: 'running' };
    });
    render(Jobs);
    await fireEvent.click(await screen.findByRole('button', { name: 'Run Now' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Running...' })).toBeDisabled());
    list.mockResolvedValue({ items: [{ ...base, last_run: { ...finished, status: 'partial', error_message: 'Mount not readable' } }] });
    events.emit('backup:completed');
    expect(await screen.findByText('Mount not readable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run Now' })).not.toBeDisabled();
  });

  it('uses the polling fallback when a completion event is missed', async () => {
    subscriptions();
    const interval = vi.spyOn(globalThis, 'setInterval');
    const list = vi.spyOn(api, 'listJobs').mockResolvedValue({ items: [{ ...base, last_run: running }] });
    render(Jobs);
    await screen.findByRole('button', { name: 'Running...' });
    list.mockResolvedValue({ items: [{ ...base, last_run: finished }] });
    const tick = interval.mock.calls.find(call => call[1] === 5000)?.[0] as (() => void) | undefined;
    expect(tick).toBeDefined();
    tick?.();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Run Now' })).not.toBeDisabled());
  });
});
