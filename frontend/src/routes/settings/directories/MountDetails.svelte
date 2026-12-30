<script lang="ts">
	import type { DockerMountInventory, DockerMountPolicy } from '$lib/types';

	export let mount: DockerMountInventory['mounts'][number];
	export let policy: DockerMountPolicy | undefined = undefined;
</script>

<div class="space-y-1 text-xs text-text-secondary break-all">
	<p>Host: {mount.source || 'Not applicable'}</p>
	<p>Arkive: {mount.arkive_path || 'Not mapped'}</p>
	<p>{mount.reason}</p>
	{#if policy}
		<p class="font-medium text-text">User policy: {policy.excluded ? 'Entire mount excluded' : `Exclude ${policy.exclude_patterns.join(', ')}`}</p>
	{/if}
	{#each mount.consumers as consumer}
		<p>{consumer.container} ({consumer.status}) → {consumer.destination} ({consumer.read_only ? 'ro' : 'rw'})</p>
	{/each}
</div>
