<script lang="ts">
	/**
	 * «Здати як ДЗ» з нотатки: вибір домашнього завдання.
	 *
	 *  • «До виконання» (status 3) → батько відкриває модалку здачі з цією
	 *    нотаткою (onsubmit);
	 *  • «На перевірці через M1 Provider» (status 2 з активним коротким
	 *    посиланням) → одразу оновлюємо вміст посилання знімком нотатки
	 *    (нова версія в історії, MyStat не викликається).
	 */
	import { untrack } from 'svelte';
	import { BookOpen, Clock, NotebookPen, RefreshCw, Search, Send } from '@lucide/svelte';
	import { api, type HwItem, type M1LinkView } from '$lib/api/client';
	import { friendlyError } from '$lib/errors';
	import { springIn } from '$lib/motion';
	import { showToast } from '$lib/stores/toast.svelte';
	import { Badge, Dialog, EmptyState, ErrorState, Skeleton, confirm } from '$lib/ui';

	let {
		open = $bindable(false),
		account = 0,
		noteId,
		noteTitle = '',
		onsubmit,
		onclose
	}: {
		open?: boolean;
		account?: number;
		noteId: number;
		noteTitle?: string;
		/** обрано ДЗ «до виконання» — відкрити модалку здачі з нотаткою */
		onsubmit?: (hw: HwItem) => void;
		onclose?: () => void;
	} = $props();

	let loading = $state(false);
	let loadErr = $state('');
	let pending = $state<HwItem[]>([]);
	let review = $state<{ hw: HwItem; link: M1LinkView }[]>([]);
	let q = $state('');
	let busySlug = $state('');
	let gen = 0;

	$effect(() => {
		const isOpen = open;
		const acc = account;
		untrack(() => {
			if (isOpen && acc) void load();
			else gen++;
		});
	});

	async function load(): Promise<void> {
		const g = ++gen;
		loading = true;
		loadErr = '';
		q = '';
		try {
			const [hwv, lk] = await Promise.all([api.homework(account), api.links(account)]);
			if (g !== gen) return;
			const active = new Map<number, M1LinkView>();
			// найновіше активне посилання кожного ДЗ (список уже новіші першими)
			for (const l of lk.items) if (l.active && !active.has(l.homework_id)) active.set(l.homework_id, l);
			pending = hwv.items.filter((h) => h.status === 3);
			review = hwv.items
				.filter((h) => h.status === 2 && active.has(h.id))
				.map((h) => ({ hw: h, link: active.get(h.id) as M1LinkView }));
		} catch (e) {
			if (g === gen) loadErr = friendlyError(e);
		} finally {
			if (g === gen) loading = false;
		}
	}

	function match(h: HwItem): boolean {
		const s = q.trim().toLowerCase();
		return !s || `${h.title} ${h.subject}`.toLowerCase().includes(s);
	}
	const fPending = $derived(pending.filter(match));
	const fReview = $derived(review.filter((r) => match(r.hw)));

	function fmtDate(s: string | null): string {
		if (!s) return '';
		const d = new Date(s);
		return Number.isNaN(d.getTime())
			? s
			: d.toLocaleDateString('uk-UA', { day: '2-digit', month: '2-digit', year: 'numeric' });
	}

	function pick(h: HwItem): void {
		open = false;
		onsubmit?.(h);
	}

	/** Та сама нотатка вже здана цим посиланням → «Оновити з нотатки». */
	function sameNote(l: M1LinkView): boolean {
		return l.kind === 'note' && l.note?.note_id === noteId;
	}

	async function update(r: { hw: HwItem; link: M1LinkView }): Promise<void> {
		if (busySlug) return;
		const same = sameNote(r.link);
		const ok = await confirm({
			title: same ? 'Оновити здачу з нотатки?' : 'Замінити здачу нотаткою?',
			message: same
				? `Вчитель побачить поточну версію нотатки в «${r.hw.title}». Попередня версія лишиться в історії.`
				: `Замість поточного вмісту «${r.hw.title}» вчитель побачить нотатку «${noteTitle || 'Без назви'}». Попередня версія лишиться в історії — її можна повернути.`,
			confirmText: same ? 'Оновити' : 'Замінити'
		});
		if (!ok) return;
		busySlug = r.link.slug;
		try {
			const res = await api.linkFromNote(r.link.slug, noteId);
			showToast(
				res.unchanged
					? 'Нотатка не змінилась — вчитель уже бачить цю версію'
					: 'Здачу оновлено — вчитель уже бачить нову версію',
				4000,
				'success'
			);
			open = false;
			onclose?.();
		} catch (e) {
			showToast(friendlyError(e), 5000, 'error');
		} finally {
			busySlug = '';
		}
	}
</script>

<Dialog
	bind:open
	onclose={() => onclose?.()}
	size="md"
	title="Здати нотатку як ДЗ"
	description={noteTitle ? `«${noteTitle}» — оберіть домашнє завдання` : 'Оберіть домашнє завдання'}
>
	<div class="body">
		{#if !account}
			<EmptyState icon={BookOpen} title="Немає акаунта MyStat"
				description="Підключіть акаунт MyStat, щоб здавати домашні завдання." />
		{:else if loading}
			<Skeleton height={40} radius="var(--radius-sm)" />
			<Skeleton height={64} radius="var(--radius-md)" />
			<Skeleton height={64} radius="var(--radius-md)" />
		{:else if loadErr}
			<ErrorState title="Не вдалося завантажити домашні завдання" description={loadErr}
				onretry={() => void load()} />
		{:else if !pending.length && !review.length}
			<EmptyState icon={NotebookPen} title="Нема чого здавати"
				description="Немає завдань до виконання і робіт на перевірці через M1 Provider." />
		{:else}
			<label class="search">
				<Search size={14} />
				<input type="search" placeholder="Пошук за назвою або предметом…" bind:value={q}
					aria-label="Пошук домашніх завдань" />
			</label>

			{#if fPending.length}
				<h4>До виконання <Badge size="sm">{fPending.length}</Badge></h4>
				<ul>
					{#each fPending as h, i (h.id)}
						<li in:springIn|global={{ delay: Math.min(i, 8) * 35, start: 0.97, duration: 320, y: 6 }}>
							<button type="button" class="hw" onclick={() => pick(h)}>
								<span class="hw-main">
									<b>{h.title || 'Без назви'}</b>
									<small>{h.subject}{h.is_essay || h.kind === 'essay' ? ' · есе (лише текстом)' : ''}</small>
								</span>
								<span class="hw-side">
									{#if h.overdue_days}
										<Badge tone="danger" size="sm">−{h.overdue_days} дн.</Badge>
									{:else if h.due}
										<small class="due"><Clock size={11} /> {fmtDate(h.due)}</small>
									{/if}
									<span class="go"><Send size={14} /> Здати</span>
								</span>
							</button>
						</li>
					{/each}
				</ul>
			{/if}

			{#if fReview.length}
				<h4>На перевірці через M1 Provider <Badge size="sm">{fReview.length}</Badge></h4>
				<p class="hint">Вміст посилання оновиться одразу — MyStat і дата здачі не змінюються.</p>
				<ul>
					{#each fReview as r, i (r.hw.id)}
						<li in:springIn|global={{ delay: Math.min(i, 8) * 35, start: 0.97, duration: 320, y: 6 }}>
							<button type="button" class="hw" disabled={!!busySlug} onclick={() => void update(r)}>
								<span class="hw-main">
									<b>{r.hw.title || 'Без назви'}</b>
									<small>{r.hw.subject} · {sameNote(r.link)
										? 'здано цією нотаткою'
										: r.link.kind === 'note'
											? 'здано іншою нотаткою'
											: r.link.kind === 'url'
												? 'здано посиланням'
												: 'здано файлом'}</small>
								</span>
								<span class="hw-side">
									<span class="go" class:busy={busySlug === r.link.slug}>
										<RefreshCw size={14} />
										{busySlug === r.link.slug ? 'Оновлюю…' : sameNote(r.link) ? 'Оновити' : 'Замінити'}
									</span>
								</span>
							</button>
						</li>
					{/each}
				</ul>
			{/if}

			{#if !fPending.length && !fReview.length}
				<p class="hint">Нічого не знайдено.</p>
			{/if}
		{/if}
	</div>
</Dialog>

<style>
	.body {
		display: flex;
		flex-direction: column;
		gap: 10px;
	}
	.search {
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 8px 11px;
		border: 1px solid var(--color-border, var(--glass-border));
		border-radius: var(--radius-sm, 10px);
		background: var(--color-surface-2, var(--surface-2));
		color: var(--color-text-subtle, var(--text-dim));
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
		color: var(--color-text, var(--text));
		font: inherit;
		font-size: 13px;
	}
	.search input:focus {
		outline: none;
	}
	h4 {
		display: flex;
		align-items: center;
		gap: 6px;
		margin: 6px 0 0;
		font-size: var(--text-sm, 13px);
		color: var(--color-text-subtle, var(--text-dim));
	}
	ul {
		display: flex;
		flex-direction: column;
		gap: 6px;
		margin: 0;
		padding: 0;
		list-style: none;
	}
	.hw {
		display: flex;
		align-items: center;
		gap: 10px;
		width: 100%;
		padding: 10px 12px;
		border: 1px solid var(--color-border, var(--glass-border));
		border-radius: var(--radius-md, 12px);
		background: var(--color-surface-2, var(--surface-2));
		color: inherit;
		font: inherit;
		text-align: left;
		cursor: pointer;
		transition: border-color 0.15s ease, background 0.15s ease;
	}
	.hw:hover:not(:disabled) {
		border-color: var(--accent);
		background: color-mix(in srgb, var(--accent) 6%, transparent);
	}
	.hw:disabled {
		cursor: progress;
		opacity: 0.7;
	}
	.hw-main {
		display: flex;
		flex-direction: column;
		gap: 2px;
		flex: 1;
		min-width: 0;
	}
	.hw-main b {
		overflow: hidden;
		white-space: nowrap;
		text-overflow: ellipsis;
		font-size: 13.5px;
	}
	.hw-main small {
		overflow: hidden;
		white-space: nowrap;
		text-overflow: ellipsis;
		font-size: 12px;
		color: var(--color-text-subtle, var(--text-dim));
	}
	.hw-side {
		display: flex;
		flex-direction: column;
		align-items: flex-end;
		gap: 4px;
		flex-shrink: 0;
	}
	.due {
		display: inline-flex;
		align-items: center;
		gap: 3px;
		font-size: 11.5px;
		color: var(--color-text-subtle, var(--text-dim));
	}
	.go {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		font-size: 12px;
		font-weight: 600;
		color: var(--accent);
	}
	.go.busy {
		opacity: 0.7;
	}
	.hint {
		margin: -4px 0 0;
		font-size: var(--text-xs, 12px);
		color: var(--color-text-subtle, var(--text-dim));
	}
</style>
