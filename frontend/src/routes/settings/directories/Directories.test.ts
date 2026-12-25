import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { api } from '$lib/api/client';
import Directories from './+page.svelte';

const existing = { id: 'a', path: '/data/app-a', label: 'App A', enabled: false, exclude_patterns: ['cache/'] };

describe('Watched directory exclusions', () => {
	beforeEach(() => {
		vi.spyOn(api, 'listDirectories').mockResolvedValue({ directories: [existing] });
		vi.spyOn(api, 'getSettings').mockResolvedValue({ docker_mount_exclusions: '[]' } as any);
	});
	afterEach(() => { vi.restoreAllMocks(); });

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
		await screen.findByText('No verified mount mapping into Arkive');
		expect(screen.getByText('stopped-app (exited) → /data (rw)')).toBeInTheDocument();
		expect(add).not.toHaveBeenCalled();
	});
});


describe('Persistent Docker mount exclusions', () => {
	afterEach(() => { vi.restoreAllMocks(); });
	it('saves an intentional exclusion for an unavailable mount without changing watched directories', async () => {
		vi.spyOn(api, 'listDirectories').mockResolvedValue({ directories: [] });
		vi.spyOn(api, 'getSettings').mockResolvedValue({ docker_mount_exclusions: '[]' } as any);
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
