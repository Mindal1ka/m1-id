<script lang="ts">
	/**
	 * Вибір нотатки для здачі як ДЗ: пошук + список (назва, дата зміни,
	 * початок тексту). Використовується в модалці здачі та «Змінити здачу».
	 */
	import { NotebookPen, Pin, Search } from '@lucide/svelte';
	import { api, type NoteItem } from '$lib/api/client';
	import { friendlyError } from '$lib/errors';
	import { springIn } from '$lib/motion';

	let {
		selected = null,
		onpick
	}: {
		selected?: number | null;
		onpick?: (n: NoteItem) => void;
	} = $props();

	let q = $state('');
	let items = $state<NoteItem[]>([]);
	let loading = $state(true);
	let err = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;
	let gen = 0;

	async function load(): Promise<void> {
		const g = ++gen;
		try {
			const res = await api.notesList(q.trim());
			if (g !== gen) return;
			items = res.items;
			err = '';
		} catch (e) {
			if (g === gen) err = friendlyError(e);
		} finally {
			if (g === gen) loading = false;
		}
	}
	void load();

	$effect(() => () => clearTimeout(timer));

	function onSearch(): void {
		clearTimeout(timer);
		timer = setTimeout(() => void load(), 250);
	}

	/** Дата зміни: «12 лист.», для старих — з роком. */
	function fmtDate(iso: string): string {
		if (!iso) return '';
		const s = /[zZ]$|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z';
		const d = new Date(s);
		if (Number.isNaN(d.getTime())) return '';
		const sameYear = d.getFullYear() === new Date().getFullYear();
		return d.toLocaleDateString('uk-UA', {
			day: 'numeric',
			month: 'short',
			...(sameYear ? {} : { year: 'numeric' })
		});
	}
</script>

<div class="npl">
	<label class="search">
		<Search size={14} />
		<input type="search" placeholder="Пошук нотаток…" bind:value={q} oninput={onSearch}
			aria-label="Пошук нотаток" />
	</label>

	{#if err}
		<p class="err" role="alert">⚠ {err}</p>
	{/if}

	<div class="list" role="listbox" aria-label="Нотатки">
		{#if loading}
			<p class="muted">Завантаження…</p>
		{:else if items.length === 0}
			<div class="empty">
				<NotebookPen size={22} />
				<span>{q.trim() ? 'Нічого не знайдено' : 'Нотаток ще немає — створіть їх у вкладці «Нотатки»'}</span>
			</div>
		{:else}
			{#each items as n, i (n.id)}
				<button type="button" class="it" class:on={selected === n.id} role="option"
					aria-selected={selected === n.id}
					in:springIn={{ delay: Math.min(i, 8) * 30, start: 0.97, duration: 300, y: 6 }}
					onclick={() => onpick?.(n)}>
					<span class="r1">
						<b>{n.title || 'Без назви'}</b>
						{#if n.pinned}<Pin size={12} />{/if}
						<small>{fmtDate(n.updated_at)}</small>
					</span>
					<span class="pv">{n.preview || 'Порожня нотатка'}</span>
				</button>
			{/each}
		{/if}
	</div>
</div>

<style>
	.npl {
		display: flex;
		flex-direction: column;
		gap: 8px;
		min-width: 0;
	}
	.search {
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 8px 11px;
		border: 1px solid var(--glass-border, var(--color-border));
		border-radius: var(--radius-sm, 10px);
		background: var(--surface-2, var(--color-surface-2));
		color: var(--text-dim, var(--color-text-subtle));
	}
	.search:focus-within {
		border-color: var(--accent);
		color: var(--accent);
	}
	.search input {
		flex: 1;
		min-width: 0;
		border: none;
		background: transparent;
		color: var(--text, var(--color-text));
		font: inherit;
		font-size: 13px;
	}
	.search input:focus {
		outline: none;
	}
	.list {
		display: flex;
		flex-direction: column;
		gap: 6px;
		max-height: min(300px, 40dvh);
		overflow-y: auto;
		overscroll-behavior: contain;
		padding-right: 2px;
	}
	.it {
		display: flex;
		flex-direction: column;
		gap: 3px;
		width: 100%;
		padding: 9px 11px;
		border: 1px solid var(--glass-border, var(--color-border));
		border-radius: var(--radius-sm, 10px);
		background: var(--surface-2, var(--color-surface-2));
		color: inherit;
		font: inherit;
		text-align: left;
		cursor: pointer;
		transition: border-color 0.15s ease, background 0.15s ease;
	}
	.it:hover {
		border-color: color-mix(in srgb, var(--accent) 55%, transparent);
	}
	.it.on {
		border-color: var(--accent);
		background: color-mix(in srgb, var(--accent) 9%, transparent);
	}
	.r1 {
		display: flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
		color: var(--text-dim, var(--color-text-subtle));
	}
	.r1 b {
		flex: 1;
		min-width: 0;
		overflow: hidden;
		white-space: nowrap;
		text-overflow: ellipsis;
		font-size: 13.5px;
		color: var(--text, var(--color-text));
	}
	.r1 small {
		flex-shrink: 0;
		font-size: 11.5px;
		color: var(--text-faint, var(--color-text-subtle));
	}
	.pv {
		display: -webkit-box;
		-webkit-line-clamp: 2;
		line-clamp: 2;
		-webkit-box-orient: vertical;
		overflow: hidden;
		font-size: 12px;
		line-height: 1.4;
		color: var(--text-dim, var(--color-text-subtle));
	}
	.empty {
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 6px;
		padding: 18px 10px;
		text-align: center;
		font-size: 12.5px;
		color: var(--text-faint, var(--color-text-subtle));
	}
	.muted {
		margin: 0;
		padding: 10px;
		font-size: 12.5px;
		color: var(--text-faint, var(--color-text-subtle));
	}
	.err {
		margin: 0;
		font-size: 12.5px;
		color: var(--danger, var(--color-danger));
	}
</style>
