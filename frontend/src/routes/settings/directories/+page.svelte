<script lang="ts">
	import Header from '$lib/components/layout/Header.svelte';
	import { api } from '$lib/api/client';
	import type { DockerMountInventory, DockerMountPolicy, MountCoveragePreview } from '$lib/types';
	import { addToast } from '$lib/stores/app';
	import { onMount } from 'svelte';
	import { FolderOpen, Search, Plus, Check, ShieldCheck, ShieldAlert, Shield } from 'lucide-svelte';
	import FormInput from '$lib/components/ui/FormInput.svelte';
	import StatusBadge from '$lib/components/shared/StatusBadge.svelte';
	import ModalShell from '$lib/components/ui/ModalShell.svelte';
	import MountDetails from './MountDetails.svelte';

	let inventory: DockerMountInventory | null = null;
	let mountScanning = false;
	let mountError = '';
	let policies: DockerMountPolicy[] = [];
	let policyRevision: string | null = null;
	let automaticEnabled: boolean | null = null;
	let policyError = '';
	let editingPolicy: DockerMountPolicy | null = null;
	let policyExcluded = false;
	let policyPatterns = '';
	let policySaving = false;

	const viewOptions = ['grid', 'table', 'list'] as const;
	type MountView = typeof viewOptions[number];
	type Mount = DockerMountInventory['mounts'][number];
	let view: MountView = 'grid';
	let search = '';
	let accessFilter = 'all';
	let typeFilter = 'all';
	let policyFilter = 'all';
	let expanded: string[] = [];
	let jobs: { id: string; name: string; type: string }[] = [];
	let previewJob = '';
	let preview: MountCoveragePreview | null = null;
	let previewError = '';
	let previewBusy = false;
	let previewGeneration = 0;
	function invalidatePreview() { previewGeneration++; preview = null; previewError = ''; previewBusy = false; }
	async function loadPreviewJobs() {
		try {
			const result = await api.listJobs();
			jobs = (result.items || result.jobs || []).filter((j: any) => ['full', 'custom'].includes(j.type || 'full'));
			if (!jobs.some(j => j.id === previewJob)) previewJob = jobs[0]?.id || '';
		} catch (e: any) { jobs = []; previewJob = ''; previewError = e.message || 'Could not load jobs'; }
	}
	async function runPreview() {
		invalidatePreview();
		const generation = previewGeneration;
		previewBusy = true;
		try {
			const result = await api.previewDockerMounts(previewJob);
			if (generation === previewGeneration) preview = result;
		} catch (e: any) {
			if (generation === previewGeneration) previewError = e.message || 'Preview failed';
		} finally { if (generation === previewGeneration) previewBusy = false; }
	}
	function setView(next: MountView) {
		view = next;
		try { localStorage.setItem('arkive.mountView', next); } catch { /* optional preference */ }
	}
	function policyFor(mount: Mount, saved: DockerMountPolicy[]) {
		return saved.find(p => mountKey(p) === mountKey(mount));
	}
	function canEdit(mount: Mount) {
		return mount.status !== 'excluded' && (mount.type === 'bind' || mount.type === 'volume') &&
			mount.source.startsWith('/') && (mount.type !== 'volume' || !!mount.volume_name);
	}
	function mountName(mount: Mount) {
		return mount.volume_name || mount.source || mount.type;
	}
	function policyState(mount: Mount, saved: DockerMountPolicy[]) {
		if (mount.status === 'excluded') return 'system';
		const rule = policyFor(mount, saved);
		return rule?.excluded ? 'user' : mount.status === 'unavailable' ? 'unmanaged' : rule?.exclude_patterns.length ? 'filtered' : 'eligible';
	}
	const categories = [
		{ id: 'eligible', label: 'Accessible, no rule' },
		{ id: 'filtered', label: 'Partial filters' },
		{ id: 'user', label: 'User excluded' },
		{ id: 'system', label: 'System excluded' },
		{ id: 'unmanaged', label: 'Unavailable, not excluded' }
	];
	function stateLabel(state: string) { return categories.find(c => c.id === state)?.label ?? state; }
	function stateColor(state: string) {
		return state === 'unmanaged' ? 'text-warning' : state === 'eligible' || state === 'filtered' ? 'text-success' : 'text-text-secondary';
	}
	$: rows = (inventory?.mounts || []).map((mount, index) => ({
		mount, index, state: policyState(mount, policies), policy: policyFor(mount, policies)
	}));
	$: visible = rows.filter(({ mount, state, policy }) =>
		(accessFilter === 'all' || mount.status === accessFilter) &&
		(typeFilter === 'all' || mount.type === typeFilter) &&
		(policyFilter === 'all' || state === policyFilter) &&
		JSON.stringify({ mount, policy }).toLowerCase().includes(search.trim().toLowerCase())
	);
	function toggleDetails(key: string) { expanded = expanded.includes(key) ? expanded.filter(k => k !== key) : [...expanded, key]; }

	function mountKey(mount: Pick<DockerMountPolicy, 'type' | 'source' | 'volume_name'> | DockerMountInventory['mounts'][number]): string {
		return mount.type === 'volume' ? `volume:${mount.volume_name}` : `bind:${mount.source}`;
	}

	async function loadPolicies() {
		invalidatePreview();
		policyRevision = null;
		automaticEnabled = null;
		policyError = '';
		try {
			const settings = await api.getSettings();
			const raw = settings.docker_mount_exclusions ?? '[]';
			const parsed = JSON.parse(raw);
			if (!Array.isArray(parsed)) throw new Error('Invalid saved mount policies');
			policies = parsed;
			policyRevision = raw;
			automaticEnabled = settings.automatic_docker_backup === true;
		} catch (e: any) {
			policyError = e.message || 'Could not load mount policies';
		}
	}

	function editMountPolicy(mount: DockerMountInventory['mounts'][number] | DockerMountPolicy) {
		if (policyRevision === null || policySaving || (mount.type !== 'bind' && mount.type !== 'volume')) return;
		const saved = policies.find(p => mountKey(p) === mountKey(mount));
		editingPolicy = { type: mount.type, source: mount.source, volume_name: mount.type === 'volume' ? mount.volume_name : null,
			excluded: saved?.excluded ?? false, exclude_patterns: saved?.exclude_patterns ?? [] };
		policyExcluded = editingPolicy.excluded;
		policyPatterns = editingPolicy.exclude_patterns.join('\n');
		policyError = '';
	}

	function closeMountPolicy() {
		if (policySaving) return;
		editingPolicy = null;
		policyError = '';
	}

	async function saveMountPolicy(remove = false) {
		if (!editingPolicy || policyRevision === null || policySaving) return;
		policySaving = true;
		policyError = '';
		const next = policies.filter(p => mountKey(p) !== mountKey(editingPolicy!));
		const patterns = parseExcludes(policyPatterns);
		if (!remove && (policyExcluded || patterns.length)) {
			next.push({ ...editingPolicy, excluded: policyExcluded, exclude_patterns: patterns });
		}
		try {
			const result = await api.updateDockerMountPolicies(policyRevision, JSON.stringify(next));
			invalidatePreview();
			policies = JSON.parse(result.value);
			policyRevision = result.value;
			editingPolicy = null;
			addToast({ type: 'success', message: 'Mount policy saved' });
		} catch (e: any) {
			policyError = e.message || 'Could not save mount policy';
		} finally {
			policySaving = false;
		}
	}


	async function scanDockerMounts() {
		if (mountScanning) return;
		invalidatePreview();
		expanded = [];
		mountScanning = true;
		inventory = null;
		mountError = '';
		try {
			inventory = await api.scanDockerMounts();
			await loadPreviewJobs();
		} catch (e: any) {
			mountError = e.message || 'Docker mount discovery failed';
		} finally {
			mountScanning = false;
		}
	}

	let directories: any[] = [];
	let suggestions: any[] = [];
	let loading = true;
	let scanning = false;
	let scanned = false;
	let error = '';
	let newPath = '';
	let newLabel = '';
	let newExcludes = '';
	let editingId = '';
	let editExcludes = '';
	let savingExcludes = false;

	function parseExcludes(text: string): string[] {
		return [...new Set(text.split(/\r?\n/).map(line => line.trim()).filter(Boolean))];
	}
	let addingPaths = new Set<string>();
	let addingManual = false;
	let removingId = '';

	function formatBytes(bytes: number): string {
		if (!bytes || bytes <= 0) return '0 B';
		const units = ['B', 'KB', 'MB', 'GB', 'TB'];
		const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
		return `${(bytes / Math.pow(1024, i)).toFixed(1)} ${units[i]}`;
	}

	onMount(async () => {
		try { const stored = localStorage.getItem('arkive.mountView'); if (stored === 'grid' || stored === 'table' || stored === 'list') view = stored; } catch { /* optional preference */ }
		try {
			const result = await api.listDirectories();
			directories = result.directories || [];
		} catch (e: any) {
			console.error(e);
			error = e.message || 'Failed to load directories';
		}
		loading = false;
		await loadPolicies();
	});

	async function scanForSuggestions() {
		if (scanning) return;
		scanning = true;
		try {
			const result = await api.scanDirectories();
			suggestions = (result.suggestions || []).filter((s: any) => !s.already_watched);
			scanned = true;
		} catch (e: any) {
			addToast({ type: 'error', message: e.message || 'Scan failed' });
		}
		scanning = false;
	}

	async function addSuggestion(suggestion: any) {
		if (addingPaths.has(suggestion.path)) return;
		addingPaths.add(suggestion.path);
		addingPaths = addingPaths; // trigger reactivity
		try {
			invalidatePreview();
			await api.addDirectory({
				path: suggestion.path,
				label: suggestion.label,
				exclude_patterns: suggestion.recommended_excludes || [],
				enabled: true
			});
			addToast({ type: 'success', message: `Added "${suggestion.label}"` });
			// Remove from suggestions locally instead of re-scanning.
			suggestions = suggestions.filter((s: any) => s.path !== suggestion.path);
			// Refresh the directories list.
			const dirResult = await api.listDirectories();
			directories = dirResult.directories || [];
		} catch (e: any) {
			addToast({ type: 'error', message: e.message || 'Failed to add directory' });
		}
		addingPaths.delete(suggestion.path);
		addingPaths = addingPaths; // trigger reactivity
	}

	async function addDir() {
		if (addingManual) return;
		addingManual = true;
		const addedPath = newPath;
		try {
			invalidatePreview();
			await api.addDirectory({
				path: newPath,
				label: newLabel || newPath.split('/').pop() || newPath,
				exclude_patterns: parseExcludes(newExcludes),
				enabled: true
			});
			addToast({ type: 'success', message: 'Directory added' });
			newPath = '';
			newLabel = '';
			newExcludes = '';
			const result = await api.listDirectories();
			directories = result.directories || [];
			// Remove from suggestions if it was there.
			if (scanned) {
				suggestions = suggestions.filter((s: any) => s.path !== addedPath);
			}
		} catch (e: any) {
			addToast({ type: 'error', message: e.message || 'Failed to add directory' });
		}
		addingManual = false;
	}

	function startEdit(dir: any) {
		editingId = dir.id;
		editExcludes = (dir.exclude_patterns || []).join('\n');
	}

	async function saveExcludes(dir: any) {
		if (savingExcludes) return;
		savingExcludes = true;
		try {
			const patterns = parseExcludes(editExcludes);
			invalidatePreview();
			await api.updateDirectory(dir.id, {
				path: dir.path,
				label: dir.label ?? dir.path,
				enabled: dir.enabled,
				exclude_patterns: patterns
			});
			directories = directories.map(d => d.id === dir.id ? { ...d, exclude_patterns: patterns } : d);
			editingId = '';
			addToast({ type: 'success', message: 'Exclusions saved' });
		} catch (e: any) {
			addToast({ type: 'error', message: e.message || 'Failed to save exclusions' });
		} finally {
			savingExcludes = false;
		}
	}

	async function removeDir(id: string) {
		if (removingId) return;
		removingId = id;
		try {
			invalidatePreview();
			await api.deleteDirectory(id);
			directories = directories.filter(d => d.id !== id);
			if (editingId === id) editingId = '';
			addToast({ type: 'success', message: 'Directory removed' });
		} catch (e: any) {
			addToast({ type: 'error', message: e.message || 'Failed to remove directory' });
		}
		removingId = '';
	}
</script>

<Header title="Watched Directories" />

<main class="p-6 space-y-6">
	{#if error}
		<div class="p-4 bg-danger-bg border border-danger/30 rounded text-danger text-sm" role="alert">{error}</div>
	{/if}

	<!-- Discover Suggestions -->
	<div class="card">
		<div class="flex items-center justify-between mb-4">
			<div>
				<h3 class="font-semibold text-text">Discover Directories</h3>
				<p class="text-xs text-text-secondary mt-1">Scan your server for directories that should be backed up.</p>
			</div>
			<button on:click={scanForSuggestions} disabled={scanning} class="btn-primary flex items-center gap-2 disabled:opacity-50">
				<Search size={14} />
				{scanning ? 'Scanning...' : 'Scan'}
			</button>
		</div>

		{#if scanning}
			<div class="space-y-3">
				{#each Array(3) as _}
					<div class="rounded-lg border border-border bg-bg-elevated/50 animate-skeleton h-16"></div>
				{/each}
			</div>
		{:else if scanned && suggestions.length === 0}
			<div class="rounded-lg border border-success/30 bg-success/10 p-4 text-center">
				<Check size={24} class="text-success mx-auto mb-2" />
				<p class="text-sm text-text">All discovered directories are already watched.</p>
			</div>
		{:else if suggestions.length > 0}
			<div class="space-y-2">
				{#each suggestions as suggestion}
					<div class="rounded-lg border border-border bg-bg-elevated/50 p-3 flex items-center justify-between gap-3">
						<div class="flex items-center gap-3 min-w-0">
							<div class="w-8 h-8 rounded-lg flex items-center justify-center shrink-0
								{suggestion.priority === 'critical' ? 'bg-danger/10 border border-danger/30' :
								 suggestion.priority === 'recommended' ? 'bg-primary/10 border border-primary/30' :
								 'bg-bg-surface border border-border'}">
								{#if suggestion.priority === 'critical'}
									<ShieldAlert size={14} class="text-danger" />
								{:else if suggestion.priority === 'recommended'}
									<ShieldCheck size={14} class="text-primary" />
								{:else}
									<Shield size={14} class="text-text-secondary" />
								{/if}
							</div>
							<div class="min-w-0">
								<div class="flex items-center gap-2">
									<p class="text-sm font-medium text-text">{suggestion.label}</p>
									<!-- Theme -bg tokens: accent text on a /20 tint is under 4.5:1. -->
									<span class="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium uppercase tracking-wide
										{suggestion.priority === 'critical' ? 'bg-danger-bg text-danger' :
										 suggestion.priority === 'recommended' ? 'bg-primary-bg text-primary' :
										 'bg-bg-surface text-text-secondary'}">
										{suggestion.priority}
									</span>
								</div>
								<p class="text-xs text-text-secondary font-mono mt-0.5 truncate">{suggestion.path}</p>
								<p class="text-[11px] text-text-muted mt-0.5">
									{suggestion.reason}
									{#if suggestion.size_bytes > 0}
										&middot; {formatBytes(suggestion.size_bytes)}
									{/if}
									{#if suggestion.file_count > 0}
										&middot; {suggestion.file_count.toLocaleString()}{suggestion.file_count >= 5000 ? '+' : ''} files
									{/if}
								</p>
								{#if suggestion.recommended_excludes?.length}
									<p class="text-xs text-text-secondary mt-1">Excludes: {suggestion.recommended_excludes.join(', ')}</p>
								{/if}
							</div>
						</div>
						<button
							on:click={() => addSuggestion(suggestion)}
							disabled={addingPaths.has(suggestion.path)}
							class="btn-primary flex items-center gap-1.5 text-xs px-3 py-1.5 shrink-0 disabled:opacity-50"
						>
							<Plus size={12} />
							{addingPaths.has(suggestion.path) ? 'Adding...' : 'Add'}
						</button>
					</div>
				{/each}
			</div>
		{/if}
	</div>

	<!-- Docker mount inventory and persistent opt-out policies. -->
	<div class="card space-y-3">
		<div class="flex items-center justify-between gap-3">
			<div>
				<h3 class="font-semibold text-text">Docker Mount Discovery</h3>
				<p class="text-xs text-text-secondary mt-1">Inventory of running and stopped containers. Discovery does not enable backups.</p>
			</div>
			<button on:click={scanDockerMounts} disabled={mountScanning || policySaving} class="btn-primary shrink-0 disabled:opacity-50">
				{mountScanning ? 'Scanning...' : 'Scan Docker mounts'}
			</button>
		</div>
		{#if mountError}<p class="text-danger text-sm" role="alert">{mountError}</p>{/if}
		{#if inventory}
			<p class="text-sm text-text-secondary">{inventory.container_count} containers · {inventory.mounts.length} distinct mounts</p>
			{#if !inventory.mapping_verified}<p class="text-sm text-text-secondary" role="status">Arkive's own container could not be identified. Host paths cannot be verified.</p>{/if}
			<p class="text-xs text-text-secondary">Inventory and direct saved policies, not proof of backup coverage. Inherited filters and job rules are evaluated in the preview below.</p>
			{#if policyRevision === null}
				<p class="text-sm text-warning" role="status">Saved policies have not been verified. Counts may be incomplete.</p>
			{:else if automaticEnabled === false}
				<p class="text-xs text-warning">Automatic Docker Backup is off. Saved mount policies are not applied to backups.</p>
			{/if}
			<div class="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-5 gap-2">
				{#each categories as category}
					<button class="border rounded-lg p-2 text-left {policyFilter === category.id ? 'border-primary bg-primary/10' : 'border-border'}"
						aria-pressed={policyFilter === category.id}
						on:click={() => policyFilter = policyFilter === category.id ? 'all' : category.id}>
						<span class="block text-lg font-semibold {stateColor(category.id)}">{rows.filter(r => r.state === category.id).length}</span>
						<span class="text-xs text-text-secondary">{category.label}</span>
					</button>
				{/each}
			</div>
			<div class="flex flex-wrap gap-2 items-center">
				<input aria-label="Search mounts" placeholder="Search mount, path or container" bind:value={search}
					class="flex-1 min-w-40 bg-bg-input border border-border rounded p-2 text-sm" />
				<select aria-label="Access filter" bind:value={accessFilter} class="bg-bg-input border border-border rounded p-2 text-sm">
					<option value="all">All access states</option>
					<option value="accessible">Accessible</option>
					<option value="unavailable">Unavailable</option>
					<option value="excluded">System excluded</option>
				</select>
				<select aria-label="Mount type" bind:value={typeFilter} class="bg-bg-input border border-border rounded p-2 text-sm">
					<option value="all">All types</option>
					{#each [...new Set(rows.map(r => r.mount.type))] as type}<option value={type}>{type}</option>{/each}
				</select>
				<select aria-label="Policy filter" bind:value={policyFilter} class="bg-bg-input border border-border rounded p-2 text-sm">
					<option value="all">All policies</option>
					{#each categories as category}<option value={category.id}>{category.label}</option>{/each}
				</select>
				<button class="btn-secondary text-xs" on:click={() => { search = ''; accessFilter = typeFilter = policyFilter = 'all'; }}>Clear filters</button>
			</div>
			<div class="flex flex-wrap items-center gap-2">
				<span class="text-xs text-text-secondary mr-auto" role="status">Showing {visible.length} of {rows.length} mounts</span>
				{#each viewOptions as option}
					<button class="btn-secondary text-xs {view === option ? 'border-primary text-primary' : ''}"
						aria-pressed={view === option} on:click={() => setView(option)}>{option === 'grid' ? 'Mosaic' : option === 'table' ? 'Table' : 'List'}</button>
				{/each}
			</div>
			{#if visible.length === 0}<p class="text-sm text-text-secondary">No matching mounts.</p>{/if}
			{#if view === 'table'}
				<div class="overflow-x-auto">
					<table class="w-full text-left text-sm" aria-label="Docker mounts">
						<thead><tr class="border-b border-border"><th scope="col" class="p-2">Mount</th><th scope="col" class="p-2">Access</th><th scope="col" class="p-2">Policy</th><th scope="col" class="p-2">Actions</th></tr></thead>
						<tbody>
							{#each visible as { mount, state, policy, index } (index)}
								<tr class="border-b border-border">
									<td class="p-2 break-all">{mountName(mount)}<p class="text-xs text-text-secondary">{mount.type}</p></td>
									<td class="p-2">{mount.status}</td>
									<td class="p-2 {stateColor(state)}">{stateLabel(state)}</td>
									<td class="p-2"><div class="flex flex-wrap gap-1">
										<button class="btn-secondary text-xs" aria-label={`Details for ${mountName(mount)}`} aria-expanded={expanded.includes(String(index))} on:click={() => toggleDetails(String(index))}>Details</button>
										{#if canEdit(mount)}
											<button class="btn-secondary text-xs" disabled={policyRevision === null || policySaving} on:click={() => editMountPolicy(mount)} aria-label={`Edit mount policy for ${mountName(mount)}`}>Edit</button>
										{/if}
									</div></td>
								</tr>
								{#if expanded.includes(String(index))}
									<tr><td colspan="4" class="p-3"><MountDetails {mount} {policy} /></td></tr>
								{/if}
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<div class={view === 'grid' ? 'grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4 gap-3' : 'space-y-2'}>
					{#each visible as { mount, state, policy, index } (index)}
						<div class="rounded-lg border border-border p-3 space-y-2 min-w-0 flex flex-col">
							<p class="text-sm font-medium text-text break-all" title={mountName(mount)}>{view === 'list' ? mountName(mount) : mount.volume_name || mount.source.split('/').filter(Boolean).slice(-2).join('/') || mount.type}</p>
							<p class="text-xs text-text-secondary">{mount.type} · {mount.status}</p>
							<p class="text-xs font-medium {stateColor(state)}">{stateLabel(state)}</p>
							{#if view === 'list' || expanded.includes(String(index))}
								<MountDetails {mount} {policy} />
							{:else}
								<p class="text-xs text-text-secondary break-all">{mount.consumers.map(c => c.container).join(', ')}</p>
								{#if policy}<p class="text-xs break-all">User policy: {policy.excluded ? 'Entire mount excluded' : `Exclude ${policy.exclude_patterns.join(', ')}`}</p>{/if}
							{/if}
							<div class="flex flex-wrap gap-2 mt-auto pt-1">
								{#if view === 'grid'}
									<button class="btn-secondary text-xs" aria-label={`Details for ${mountName(mount)}`} aria-expanded={expanded.includes(String(index))} on:click={() => toggleDetails(String(index))}>Details</button>
								{/if}
								{#if canEdit(mount)}
									<button class="btn-secondary text-xs" disabled={policyRevision === null || policySaving} on:click={() => editMountPolicy(mount)} aria-label={`Edit mount policy for ${mountName(mount)}`}>Edit mount policy</button>
								{/if}
							</div>
						</div>
					{/each}
				</div>
			{/if}
			<div class="border-t border-border pt-3 space-y-2">
				<h4 class="font-semibold text-text">File selection preview</h4>
				<p class="text-xs text-text-secondary">Uses the backup planner with current settings. No backup, dump, upload or marker changes. Restic cache tags, exclusion markers, filesystem changes and runtime errors can change the final result; this is not a restore verification.</p>
				<div class="flex flex-wrap gap-2">
					<select aria-label="Preview job" bind:value={previewJob} on:change={invalidatePreview} class="bg-bg-input border border-border rounded p-2 text-sm">
						{#each jobs as job}<option value={job.id}>{job.name}</option>{/each}
					</select>
					<button class="btn-secondary" disabled={!previewJob || previewBusy || policySaving || policyRevision === null || addingManual || savingExcludes || removingId !== '' || addingPaths.size > 0} on:click={runPreview}>{previewBusy ? 'Planning...' : 'Preview backup selection'}</button>
				</div>
				{#if previewError}<p class="text-danger text-sm" role="alert">{previewError}</p>{/if}
				{#if preview}
					<div class="space-y-2 text-sm">
						<p>Automatic Docker backup: {preview.automatic ? 'On' : 'Off'}</p>
						<p>{preview.paths.length} selected roots · {preview.additional.length} additional Docker roots</p>
						{#if preview.warnings.length === 0}<p class="text-success">No source selection warnings.</p>{/if}
						{#each preview.warnings as warning}<p class="text-warning break-all">{warning}</p>{/each}
						<details open>
							<summary>Selected roots</summary>
							{#each preview.paths as path}<p class="text-xs font-mono break-all">{path}{preview.additional.includes(path) ? ' (automatic)' : ''}</p>{/each}
						</details>
						<details>
							<summary>Explicit exclusion patterns ({preview.excludes.length})</summary>
							{#each preview.excludes as pattern}<p class="text-xs font-mono break-all">{pattern}</p>{/each}
						</details>
					</div>
				{/if}
			</div>
		{/if}
	</div>

	<div class="card space-y-3">
		<h3 class="font-semibold text-text">Saved Docker mount exclusions</h3>
		<p class="text-xs text-text-secondary">Applied only to full and custom backups when Automatic Docker Backup is enabled. Rules also filter manual source paths and known aliases. They do not disable database dumps. Shared sources have one policy; inherited rules are evaluated by the preview, not the inventory counters.</p>
		{#if policyError && !editingPolicy}<p class="text-danger text-sm" role="alert">{policyError}</p>{/if}
		<button class="btn-secondary text-xs" disabled={policySaving} on:click={async () => { editingPolicy = null; await loadPolicies(); }}>Reload saved policies</button>
		{#if policyRevision !== null && policies.length === 0}<p class="text-sm text-text-secondary">No saved mount exclusions.</p>{/if}
		<div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4 gap-2">
		{#each policies as policy (mountKey(policy))}
			<div class="border border-border rounded-lg p-2 space-y-1">
				<p class="text-sm text-text break-all">{policy.volume_name || policy.source}</p>
				<p class="text-xs text-text-secondary">{policy.excluded ? 'Entire mount excluded' : policy.exclude_patterns.join(', ')}</p>
				<button class="btn-secondary text-xs" disabled={policyRevision === null || policySaving} on:click={() => editMountPolicy(policy)} aria-label={`Edit saved policy for ${policy.volume_name || policy.source}`}>Edit saved policy</button>
			</div>
		{/each}
		</div>

	</div>

	<!-- Manual Add -->
	<div class="card">
		<h3 class="font-semibold text-text mb-4">Add Directory Manually</h3>
		<div class="grid grid-cols-1 md:grid-cols-2 gap-3 items-end">
			<div class="md:col-span-1">
				<FormInput
					id="new-dir-path"
					label="Path"
					bind:value={newPath}
					placeholder="/mnt/user/scripts"
					mono={true}
				/>
			</div>
			<div class="md:col-span-1">
				<FormInput
					id="new-dir-label"
					label="Label (optional)"
					bind:value={newLabel}
					placeholder="Scripts"
				/>
			</div>
		</div>
		<div class="mt-3 space-y-1">
			<label for="new-dir-excludes" class="text-sm font-medium text-text">Exclude patterns (optional, one per line)</label>
			<textarea id="new-dir-excludes" bind:value={newExcludes} rows="3"
				placeholder="*.tmp&#10;./data/&#10;cache/"
				class="w-full bg-bg-input border border-border rounded-md p-2 text-sm text-text font-mono"></textarea>
			<p class="text-xs text-text-secondary">Relative to this directory: *.tmp and cache/ match at any depth; ./data/ matches only at the root. Use * and ? for name wildcards, ** for recursive paths. No absolute paths, parent traversal, negation, brackets or backslashes.</p>
		</div>
		<button on:click={addDir} disabled={!newPath || addingManual} class="btn-primary mt-3 disabled:opacity-50">
			{addingManual ? 'Adding...' : 'Add'}
		</button>
	</div>

	<!-- Watched Directories List -->
	{#if loading}
		<div class="space-y-3">
			{#each Array(3) as _}
				<div class="card animate-skeleton h-16"></div>
			{/each}
		</div>
	{:else if directories.length === 0}
		<div class="card text-center py-12">
			<FolderOpen size={48} class="text-text-secondary mx-auto mb-4" />
			<p class="text-sm text-text-secondary">No directories configured. Use Scan above to discover directories to protect.</p>
		</div>
	{:else}
		<div>
			<h3 class="font-semibold text-text mb-1">Watched Directories ({directories.length})</h3>
			<p class="text-xs text-text-secondary mb-3">Saved exclusions apply to future file backups. Review previously saved patterns before your next backup.</p>
			<div class="space-y-3">
				{#each directories as dir}
					<div class="card">
						<div class="flex items-center justify-between gap-3">
							<div class="flex items-center gap-3 min-w-0">
								<div class="w-8 h-8 rounded-lg bg-bg-surface border border-border flex items-center justify-center shrink-0">
									<FolderOpen size={14} class="text-text-secondary" />
								</div>
								<div class="min-w-0">
									<p class="text-sm font-medium text-text">{dir.label || dir.path}</p>
									<p class="text-xs text-text-secondary font-mono mt-0.5 truncate">{dir.path}</p>
									<p class="text-xs text-text-secondary mt-1 break-all">Excludes: {(dir.exclude_patterns || []).join(', ') || 'None'}</p>
								</div>
							</div>
							<div class="flex items-center gap-3">
								<StatusBadge status={dir.enabled ? 'success' : 'warning'} size="sm" />
								<button on:click={() => startEdit(dir)} disabled={savingExcludes || removingId !== ''}
									class="btn-secondary text-xs" aria-label="Edit exclusions for {dir.label || dir.path}">Edit exclusions</button>
								<button
									on:click={() => removeDir(dir.id)}
									disabled={removingId !== '' || savingExcludes}
									class="-m-1.5 p-1.5 rounded text-text-secondary hover:text-danger disabled:opacity-50"
									aria-label="Remove {dir.label || dir.path}"
								>
									<svg class="w-4 h-4" aria-hidden="true" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" /></svg>
								</button>
							</div>
						</div>
						{#if editingId === dir.id}
							<div class="mt-3 space-y-2">
								<label for="edit-excludes-{dir.id}" class="text-sm text-text">Exclude patterns for {dir.label || dir.path} (one per line)</label>
								<textarea id="edit-excludes-{dir.id}" bind:value={editExcludes} rows="4" disabled={savingExcludes}
									class="w-full bg-bg-input border border-border rounded-md p-2 text-sm text-text font-mono"></textarea>
								<p class="text-xs text-text-secondary">These filters apply to future file backups, not existing snapshots or separate database dumps.</p>
								<div class="flex gap-2">
									<button on:click={() => saveExcludes(dir)} disabled={savingExcludes} class="btn-primary text-xs">{savingExcludes ? 'Saving...' : 'Save exclusions'}</button>
									<button on:click={() => editingId = ''} disabled={savingExcludes} class="btn-secondary text-xs">Cancel</button>
								</div>
							</div>
						{/if}
					</div>
				{/each}
			</div>
		</div>
	{/if}
</main>

<ModalShell open={editingPolicy !== null} title="Edit mount policy" maxWidth="max-w-xl"
	closeDisabled={policySaving} closeOnBackdrop={false} on:close={closeMountPolicy}>
		{#if editingPolicy}
			<div class="space-y-3">
				<p class="text-sm font-medium text-text break-all">Policy: {editingPolicy.volume_name || editingPolicy.source}</p>
				<label class="flex items-center gap-2 text-sm text-text"><input type="checkbox" bind:checked={policyExcluded} disabled={policySaving} /> Exclude entire mount</label>
				<label class="block text-sm text-text" for="mount-policy-patterns">Mount exclusion patterns (one per line)</label>
				<textarea id="mount-policy-patterns" class="w-full rounded-lg border border-border bg-bg-surface px-3 py-2 text-sm text-text font-mono" rows="3" bind:value={policyPatterns} disabled={policySaving} placeholder="*.log"></textarea>
				<p class="text-xs text-text-secondary">Relative to this mount. Use the same pattern syntax as watched directories. A whole-mount exclusion takes precedence.</p>
				{#if policyError}<p class="text-danger text-sm" role="alert">{policyError}</p>{/if}
				<div class="flex flex-wrap gap-2">
					<button class="btn-primary" disabled={policySaving || policyRevision === null} on:click={() => saveMountPolicy()}>Save mount policy</button>
					<button class="btn-secondary" disabled={policySaving || policyRevision === null} on:click={() => saveMountPolicy(true)}>Remove policy (allow inclusion)</button>
					<button class="btn-secondary" disabled={policySaving} on:click={closeMountPolicy}>Cancel</button>
				</div>
			</div>
		{/if}
</ModalShell>
