import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { api } from '$lib/api/client';
import Directories from './+page.svelte';

const existing = { id: 'a', path: '/data/app-a', label: 'App A', enabled: false, exclude_patterns: ['cache/'] };

describe('Watched directory exclusions', () => {
	beforeEach(() => {
		vi.spyOn(api, 'listDirectories').mockResolvedValue({ directories: [existing] });
		vi.spyOn(api, 'getSettings').mockResolvedValue({ docker_mount_exclusions: '[]' } as any);
	});
	afterEach(() => { vi.restoreAllMocks(); localStorage.removeItem('arkive.mountView'); });

	it('adds a directory with one normalized pattern per line', async () => {
		const add = vi.spyOn(api, 'addDirectory').mockResolvedValue({ id: 'b' });
		render(Directories);
		await screen.findByText('App A');
		await fireEvent.input(screen.getByLabelText('Path'), { target: { value: '/data/app-b' } });
		await fireEvent.input(screen.getByLabelText('Exclude patterns (optional, one per line)'), {
			target: { value: ' *.log \n\n./data/\n*.log' }
		});
		await fireEvent.click(screen.getByRole('button', { name: /^Add$/ }));
		await waitFor(() => expect(add).toHaveBeenCalledWith({
			path: '/data/app-b', label: 'app-b', enabled: true, exclude_patterns: ['*.log', './data/']
		}));
	});

	it('edits filters without changing the existing path, label or enabled state', async () => {
		const update = vi.spyOn(api, 'updateDirectory').mockResolvedValue({ status: 'updated' });
		render(Directories);
		await screen.findByText('Excludes: cache/');
		await fireEvent.click(screen.getByRole('button', { name: 'Edit exclusions for App A' }));
		const input = screen.getByLabelText('Exclude patterns for App A (one per line)');
		expect(input).toHaveValue('cache/');
		await fireEvent.input(input, { target: { value: './data/\n*.log' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Save exclusions' }));
		await waitFor(() => expect(update).toHaveBeenCalledWith('a', {
			path: existing.path, label: existing.label, enabled: false, exclude_patterns: ['./data/', '*.log']
		}));
		await screen.findByText('Excludes: ./data/, *.log');
	});

	it('keeps unsaved patterns visible after the API rejects them', async () => {
		vi.spyOn(api, 'updateDirectory').mockRejectedValue(new Error('Invalid exclusion'));
		render(Directories);
		await screen.findByText('App A');
		await fireEvent.click(screen.getByRole('button', { name: 'Edit exclusions for App A' }));
		const input = screen.getByLabelText('Exclude patterns for App A (one per line)');
		await fireEvent.input(input, { target: { value: '../outside' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Save exclusions' }));
		await waitFor(() => expect(screen.getByRole('button', { name: 'Save exclusions' })).not.toBeDisabled());
		expect(input).toHaveValue('../outside');
		expect(screen.getByText('Excludes: cache/')).toBeInTheDocument();
	});

	it('shows inaccessible Docker mounts without adding watched directories', async () => {
		const add = vi.spyOn(api, 'addDirectory');
		vi.spyOn(api, 'listJobs').mockResolvedValue({ jobs: [] });
		vi.spyOn(api, 'scanDockerMounts').mockResolvedValue({
			container_count: 1, mapping_verified: false, mounts: [{
				type: 'bind', source: '/host/app', volume_name: null, arkive_path: null,
				status: 'unavailable', reason: 'No verified mount mapping into Arkive', path_kind: null,
				consumers: [{ container: 'stopped-app', status: 'exited', destination: '/data', read_only: false, is_arkive: false }]
			}]
		});
		render(Directories);
		await screen.findByText('App A');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await fireEvent.click(await screen.findByRole('button', { name: /^List$/ }));
		await screen.findByText('No verified mount mapping into Arkive');
		expect(screen.getByText('stopped-app (exited) → /data (rw)')).toBeInTheDocument();
		expect(add).not.toHaveBeenCalled();
	});
});


describe('Persistent Docker mount exclusions', () => {
	afterEach(() => { vi.restoreAllMocks(); localStorage.removeItem('arkive.mountView'); });
	it('saves an intentional exclusion for an unavailable mount without changing watched directories', async () => {
		vi.spyOn(api, 'listDirectories').mockResolvedValue({ directories: [] });
		vi.spyOn(api, 'getSettings').mockResolvedValue({ docker_mount_exclusions: '[]' } as any);
		vi.spyOn(api, 'listJobs').mockResolvedValue({ jobs: [] });
		vi.spyOn(api, 'scanDockerMounts').mockResolvedValue({ container_count: 1, mapping_verified: true, mounts: [{
			type: 'volume', source: '/volumes/hidden/_data', volume_name: 'hidden', arkive_path: null,
			status: 'unavailable', reason: 'No verified mount mapping', path_kind: null,
			consumers: [{ container: 'app', status: 'running', destination: '/data', read_only: false, is_arkive: false }]
		}] });
		const save = vi.spyOn(api, 'updateDockerMountPolicies').mockImplementation(async (_revision, value) => ({ value }));
		const add = vi.spyOn(api, 'addDirectory');
		render(Directories);
		await screen.findByText('No saved mount exclusions.');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await fireEvent.click(await screen.findByRole('button', { name: 'Edit mount policy for hidden' }));
		await fireEvent.click(screen.getByLabelText('Exclude entire mount'));
		await fireEvent.click(screen.getByRole('button', { name: 'Save mount policy' }));
		await waitFor(() => expect(save).toHaveBeenCalledWith('[]', JSON.stringify([{
			type: 'volume', source: '/volumes/hidden/_data', volume_name: 'hidden', excluded: true, exclude_patterns: []
		}])));
		await screen.findByText('User policy: Entire mount excluded');
		expect(add).not.toHaveBeenCalled();
	});
});


describe('Docker mount coverage views', () => {
	beforeEach(() => {
		vi.spyOn(api, 'listDirectories').mockResolvedValue({ directories: [] });
		vi.spyOn(api, 'getSettings').mockResolvedValue({ automatic_docker_backup: true, docker_mount_exclusions: '[]' } as any);
		vi.spyOn(api, 'listJobs').mockResolvedValue({ jobs: [
			{ id: 'full', name: 'Full test', type: 'full' }, { id: 'db', name: 'Database test', type: 'db_dump' }
		] });
		vi.spyOn(api, 'scanDockerMounts').mockResolvedValue({ container_count: 2, mapping_verified: true, mounts: [
			{ type: 'bind', source: '/host/app', volume_name: null, arkive_path: '/data/app', status: 'accessible',
				reason: 'Root readable', path_kind: 'directory', consumers: [{ container: 'web-app', status: 'running', destination: '/data', read_only: false, is_arkive: false }] },
			{ type: 'volume', source: '/volumes/hidden/_data', volume_name: 'hidden', arkive_path: null, status: 'unavailable',
				reason: 'Not mapped', path_kind: null, consumers: [{ container: 'database-app', status: 'exited', destination: '/data', read_only: false, is_arkive: false }] }
		] });
	});
	afterEach(() => { vi.restoreAllMocks(); localStorage.removeItem('arkive.mountView'); });

	it('switches between views, persists selection and combines filters', async () => {
		const page = render(Directories);
		await screen.findByText('No saved mount exclusions.');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await screen.findByText('Showing 2 of 2 mounts');
		expect(screen.getByRole('button', { name: 'Mosaic' })).toHaveAttribute('aria-pressed', 'true');
		await fireEvent.input(screen.getByLabelText('Search mounts'), { target: { value: 'database-app' } });
		await screen.findByText('Showing 1 of 2 mounts');
		await fireEvent.change(screen.getByLabelText('Mount type'), { target: { value: 'bind' } });
		await screen.findByText('No matching mounts.');
		await fireEvent.click(screen.getByRole('button', { name: 'Clear filters' }));
		await fireEvent.change(screen.getByLabelText('Policy filter'), { target: { value: 'unmanaged' } });
		await screen.findByText('Showing 1 of 2 mounts');
		await fireEvent.click(screen.getByRole('button', { name: 'Table' }));
		expect(screen.getByRole('table', { name: 'Docker mounts' })).toBeInTheDocument();
		expect(screen.getByRole('button', { name: 'Edit mount policy for hidden' })).toBeInTheDocument();
		expect(screen.queryByRole('button', { name: 'Edit mount policy for /host/app' })).not.toBeInTheDocument();
		expect(localStorage.getItem('arkive.mountView')).toBe('table');
		page.unmount();
		render(Directories);
		await screen.findByText('No saved mount exclusions.');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await screen.findByRole('table', { name: 'Docker mounts' });
		expect(screen.getByRole('button', { name: 'Table' })).toHaveAttribute('aria-pressed', 'true');
		await fireEvent.click(screen.getByRole('button', { name: /^List$/ }));
		expect(screen.getByText('Root readable')).toBeInTheDocument();
	});

	it('opens the mount policy dialog in every view and preserves filters on cancel', async () => {
		const save = vi.spyOn(api, 'updateDockerMountPolicies');
		render(Directories);
		await screen.findByText('No saved mount exclusions.');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await screen.findByText('Showing 2 of 2 mounts');
		await fireEvent.input(screen.getByLabelText('Search mounts'), { target: { value: 'web-app' } });
		for (const view of ['Mosaic', 'Table', 'List']) {
			await fireEvent.click(screen.getByRole('button', { name: view }));
			const trigger = screen.getByRole('button', { name: 'Edit mount policy for /host/app' });
			trigger.focus();
			await fireEvent.click(trigger);
			const dialog = await screen.findByRole('dialog', { name: 'Edit mount policy' });
			await fireEvent.input(within(dialog).getByLabelText('Mount exclusion patterns (one per line)'), { target: { value: '*.log' } });
			await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
			await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
			expect(trigger).toHaveFocus();
			expect(screen.getByLabelText('Search mounts')).toHaveValue('web-app');
			expect(screen.getByRole('button', { name: view })).toHaveAttribute('aria-pressed', 'true');
		}
		expect(save).not.toHaveBeenCalled();
	});

	it('keeps the policy dialog and draft open on a rejected save', async () => {
		vi.spyOn(api, 'updateDockerMountPolicies').mockRejectedValue(new Error('Invalid mount policy'));
		render(Directories);
		await screen.findByText('No saved mount exclusions.');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await fireEvent.click(await screen.findByRole('button', { name: 'Edit mount policy for /host/app' }));
		const dialog = await screen.findByRole('dialog', { name: 'Edit mount policy' });
		const field = within(dialog).getByLabelText('Mount exclusion patterns (one per line)');
		await fireEvent.input(field, { target: { value: '../outside' } });
		await fireEvent.click(within(dialog).getByRole('button', { name: 'Save mount policy' }));
		await within(dialog).findByText('Invalid mount policy');
		expect(field).toHaveValue('../outside');
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
	});

	it('shows server-selected roots and warnings without running a job', async () => {
		const plan = vi.spyOn(api, 'previewDockerMounts').mockResolvedValue({ automatic: true,
			paths: ['/config/dumps', '/data/app'], additional: ['/data/app'], excludes: ['*.log'], warnings: ['Docker mount unavailable: hidden'] });
		const add = vi.spyOn(api, 'addDirectory');
		render(Directories);
		await screen.findByText('No saved mount exclusions.');
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await screen.findByRole('option', { name: 'Full test' });
		expect(screen.queryByRole('option', { name: 'Database test' })).not.toBeInTheDocument();
		await fireEvent.click(screen.getByRole('button', { name: 'Preview backup selection' }));
		await screen.findByText('Docker mount unavailable: hidden');
		expect(screen.getByText('/data/app (automatic)')).toBeInTheDocument();
		expect(plan).toHaveBeenCalledWith('full');
		expect(add).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Scan Docker mounts' }));
		await screen.findByText('Showing 2 of 2 mounts');
		expect(screen.queryByText('/data/app (automatic)')).not.toBeInTheDocument();
	});
});
