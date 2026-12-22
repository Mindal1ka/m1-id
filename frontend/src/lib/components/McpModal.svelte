<script lang="ts">
	import {
		Plug,
		Eye,
		EyeOff,
		RefreshCw,
		ShieldCheck,
		ShieldAlert,
		Lock,
		Boxes,
		TerminalSquare,
		AlertTriangle
	} from '@lucide/svelte';
	import { untrack } from 'svelte';
	import { api, type McpStatus, type McpAccess } from '$lib/api/client';
	import { API_BASE } from '$lib/config';
	import { friendlyError } from '$lib/errors';
	import { showToast } from '$lib/stores/toast.svelte';
	import {
		Dialog,
		Button,
		Badge,
		Segmented,
		SettingRow,
		Skeleton,
		CopyButton,
		confirm
	} from '$lib/ui';
	import { stagger } from '$lib/motion';

	let { open = $bindable(false), onclose }: { open?: boolean; onclose?: () => void } = $props();

	let st = $state<McpStatus | null>(null);
	let loading = $state(false);
	let err = $state('');
	let busy = $state('');
	let reveal = $state(false);
	let client = $state<'claude' | 'code' | 'json'>('claude');
	// відповідь застарілого запиту ігнорується
	let gen = 0;

	/** Повна адреса: API_BASE ('' у дев/на mapi-хості → поточний origin) + /mcp/<ключ>. */
	const url = $derived.by(() => {
		if (!st?.path) return '';
		const base = API_BASE || (typeof window !== 'undefined' ? window.location.origin : '');
		return base + st.path;
	});

	/** Маска ключа: показуємо початок і кінець, середину ховаємо. */
	const shownUrl = $derived.by(() => {
		if (!url || reveal) return url;
		const i = url.indexOf('/mcp/');
		if (i < 0) return url;
		const key = url.slice(i + 5);
		return url.slice(0, i + 5) + key.slice(0, 10) + '•'.repeat(18) + key.slice(-4);
	});

	const snippet = $derived.by(() => {
		if (!url) return '';
		if (client === 'code') return `claude mcp add --transport http m1id ${url}`;
		if (client === 'json')
			return JSON.stringify({ mcpServers: { m1id: { type: 'http', url } } }, null, 2);
		return url;
	});

	const enabledTools = $derived.by(() => {
		if (!st) return 0;
		const gs = new Set(st.groups);
		return st.catalog
			.filter((g) => gs.has(g.key))
			.reduce(
				(n, g) => n + g.tools.filter((t) => st!.access === 'write' || t.read_only).length,
				0
			);
	});

	async function run(tag: string, fn: () => Promise<McpStatus>, okMsg = ''): Promise<void> {
		if (busy) return;
		busy = tag;
		err = '';
		const my = ++gen;
		try {
			const next = await fn();
			if (my !== gen) return;
			st = next;
			if (okMsg) showToast(okMsg, 2500, 'success');
		} catch (ex) {
			if (my === gen) err = friendlyError(ex);
		} finally {
			if (my === gen) busy = '';
		}
	}

	async function load(): Promise<void> {
		const my = ++gen;
		loading = !st;
		err = '';
		try {
			const s = await api.mcpStatus();
			if (my === gen) st = s;
		} catch (ex) {
			if (my === gen) err = friendlyError(ex);
		} finally {
			if (my === gen) loading = false;
		}
	}

	$effect(() => {
		if (open) {
			untrack(() => {
				reveal = false;
				void load();
			});
		} else {
			gen++;
			busy = '';
		}
	});

	async function toggleEnabled(v: boolean): Promise<void> {
		if (v) {
			await run('enable', () => api.mcpEnable(), 'MCP увімкнено');
			return;
		}
		const ok = await confirm({
			title: 'Вимкнути MCP?',
			message: 'Посилання перестане працювати в усіх AI-клієнтах. Увімкнеш знову — запрацює те саме посилання.',
			confirmText: 'Вимкнути',
			danger: true
		});
		if (ok) await run('disable', () => api.mcpDisable(), 'MCP вимкнено');
	}

	async function setAccess(v: string): Promise<void> {
		if (!st || v === st.access) return;
		if (v === 'write') {
			const ok = await confirm({
				title: 'Дозволити дії?',
				message:
					'AI зможе не лише читати, а й діяти від твого імені: здавати ДЗ, купувати в магазині, замовляти їжу, писати викладачам, змінювати нотатки. Небезпечні дії клієнти зазвичай підтверджують у тебе, але не всі.',
				confirmText: 'Дозволити',
				danger: true
			});
			if (!ok) return;
		}
		await run('access', () => api.mcpSettings({ access: v as McpAccess }));
	}

	async function toggleGroup(key: string, on: boolean): Promise<void> {
		if (!st) return;
		const g = st.catalog.find((x) => x.key === key);
		if (on && g?.sensitive) {
			const ok = await confirm({
				title: `Увімкнути «${g.title}»?`,
				message: g.description,
				confirmText: 'Увімкнути',
				danger: true
			});
			if (!ok) return;
		}
		const groups = on ? [...st.groups, key] : st.groups.filter((k) => k !== key);
		await run('g:' + key, () => api.mcpSettings({ groups }));
	}

	async function rotate(): Promise<void> {
		const ok = await confirm({
			title: 'Нове посилання?',
			message: 'Старе посилання одразу перестане працювати — його доведеться замінити в усіх AI-клієнтах.',
			confirmText: 'Згенерувати',
			danger: true
		});
		if (ok) {
			reveal = false;
			await run('rotate', () => api.mcpRotate(), 'Посилання оновлено');
		}
	}

	function fmt(iso: string | null): string {
		if (!iso) return 'ще не використовувалось';
		const d = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : iso + 'Z');
		if (isNaN(d.getTime())) return '—';
		return d.toLocaleString('uk-UA', {
			day: '2-digit',
			month: '2-digit',
			hour: '2-digit',
			minute: '2-digit'
		});
	}

	function toolsWord(n: number): string {
		const a = n % 10;
		const b = n % 100;
		if (a === 1 && b !== 11) return 'інструмент';
		if (a >= 2 && a <= 4 && (b < 12 || b > 14)) return 'інструменти';
		return 'інструментів';
	}

	const clientItems = [
		{ value: 'claude', label: 'Claude / ChatGPT' },
		{ value: 'code', label: 'Claude Code' },
		{ value: 'json', label: 'JSON' }
	];
	const accessItems = [
		{ value: 'read', label: 'Лише читання' },
		{ value: 'write', label: 'Читання і дії' }
	];
</script>

<Dialog
	bind:open
	{onclose}
	size="md"
	title="MCP-сервер"
	description="Підключи M1 ID до Claude, ChatGPT, Cursor та інших AI-асистентів"
>
	<div class="body">
		{#if loading}
			<Skeleton height={56} radius="var(--radius-md)" />
			<Skeleton lines={3} />
		{:else if st}
			<div class="rows">
				<SettingRow
					icon={Plug}
					title="MCP увімкнено"
					description={st.enabled
						? `${enabledTools} ${toolsWord(enabledTools)} доступно AI`
						: 'AI-асистент отримає доступ до твоїх даних M1 ID за посиланням'}
					checked={st.enabled}
					disabled={!!busy}
					onchange={(v) => void toggleEnabled(v)}
				/>
			</div>

			{#if st.enabled && st.path}
				<div class="sections" use:stagger={{ selector: ':scope > section', step: 70, y: 10 }}>
					<!-- ===== ПОСИЛАННЯ ===== -->
					<section>
						<span class="lbl">Посилання</span>
						<div class="link" class:revealed={reveal}>
							<code title={reveal ? url : 'Натисни на око, щоб показати'}>{shownUrl}</code>
							<button
								type="button"
								class="eye"
								aria-label={reveal ? 'Сховати ключ' : 'Показати ключ'}
								title={reveal ? 'Сховати ключ' : 'Показати ключ'}
								onclick={() => (reveal = !reveal)}
							>
								{#if reveal}<EyeOff size={16} />{:else}<Eye size={16} />{/if}
							</button>
						</div>
						<div class="actions">
							<CopyButton text={url} variant="button" label="Скопіювати посилання" toast />
							<Button
								variant="ghost"
								size="sm"
								icon={RefreshCw}
								loading={busy === 'rotate'}
								disabled={!!busy}
								onclick={rotate}>Нове посилання</Button
							>
						</div>
						<p class="warn">
							<Lock size={14} />
							<span>
								Ключ доступу — прямо в посиланні. Хто має посилання, той бачить твої дані: не
								публікуй його. Якщо воно витекло — згенеруй нове.
							</span>
						</p>
						<div class="stats">
							<span>Останнє використання: <b>{fmt(st.last_used_at)}</b></span>
							{#if st.last_client}<span>Клієнт: <b>{st.last_client}</b></span>{/if}
							<span>Викликів: <b>{st.calls_count}</b></span>
						</div>
					</section>

					<!-- ===== ЯК ПІДКЛЮЧИТИ ===== -->
					<section>
						<span class="lbl"><TerminalSquare size={14} /> Як підключити</span>
						<Segmented
							block
							size="sm"
							aria-label="AI-клієнт"
							items={clientItems}
							value={client}
							onchange={(v) => (client = v as typeof client)}
						/>
						{#if client === 'claude'}
							<p class="hint">
								Claude: <b>Налаштування → Конектори → Додати власний конектор</b>, встав
								посилання. ChatGPT: <b>Налаштування → Конектори</b> (режим розробника). Авторизація
								не потрібна — ключ уже в посиланні.
							</p>
						{:else if client === 'code'}
							<p class="hint">Виконай у терміналі:</p>
						{:else}
							<p class="hint">Cursor, Windsurf, VS Code та інші — додай у конфіг MCP-серверів:</p>
						{/if}
						{#if client !== 'claude'}
							<div class="code">
								<pre>{reveal
										? snippet
										: snippet.replace(url, shownUrl)}</pre>
								<CopyButton text={snippet} label="Скопіювати" toast />
							</div>
						{/if}
					</section>

					<!-- ===== ДОСТУП ===== -->
					<section>
						<span class="lbl">
							{#if st.access === 'write'}<ShieldAlert size={14} />{:else}<ShieldCheck
									size={14}
								/>{/if}
							Доступ
						</span>
						<Segmented
							block
							aria-label="Режим доступу"
							items={accessItems}
							value={st.access}
							onchange={(v) => void setAccess(v)}
						/>
						<p class="hint">
							{#if st.access === 'write'}
								AI може діяти від твого імені: здавати ДЗ, купувати, замовляти їжу, писати
								викладачам. Небезпечні дії позначені для клієнта як такі, що потребують
								підтвердження.
							{:else}
								AI бачить дані, але нічого не змінює. Дії (здача ДЗ, покупки, замовлення) приховані.
							{/if}
						</p>
					</section>

					<!-- ===== РОЗДІЛИ ===== -->
					<section>
						<span class="lbl"><Boxes size={14} /> Розділи</span>
						<div class="rows">
							{#each st.catalog as g (g.key)}
								{@const n = g.tools.filter((t) => st!.access === 'write' || t.read_only).length}
								<SettingRow
									title={g.title}
									description={`${g.description} · ${n} ${toolsWord(n)}`}
									checked={st.groups.includes(g.key)}
									disabled={!!busy || n === 0}
									onchange={(v) => void toggleGroup(g.key, v)}
								/>
							{/each}
						</div>
					</section>
				</div>
			{:else if st.enabled && !st.path}
				<p class="warn">
					<AlertTriangle size={14} />
					<span>Ключ не вдалося відновити. Згенеруй нове посилання.</span>
				</p>
				<div><Button icon={RefreshCw} onclick={rotate} loading={busy === 'rotate'}>Нове посилання</Button></div>
			{:else}
				<div class="intro">
					<p>
						<b>MCP</b> (Model Context Protocol) дає AI-асистенту доступ до M1 ID: розкладу, оцінок,
						домашніх завдань, нотаток, харчування й іншого. Ти отримаєш посилання — встав його в
						Claude, ChatGPT, Cursor чи будь-який MCP-клієнт.
					</p>
					<p class="hint">
						Спершу доступ лише на читання й без паролів — розширити можна тут же.
						<Badge size="sm" tone="info">{st.tools_total} {toolsWord(st.tools_total)}</Badge>
					</p>
				</div>
			{/if}
		{/if}

		{#if err}
			<p class="err" role="alert"><AlertTriangle size={14} /> {err}</p>
		{/if}
	</div>
</Dialog>

<style>
	.body,
	.sections {
		display: flex;
		flex-direction: column;
		gap: var(--space-5);
	}

	section {
		display: flex;
		flex-direction: column;
		gap: var(--space-2);
	}

	.rows {
		display: flex;
		flex-direction: column;
		gap: var(--space-1);
	}

	.lbl {
		display: inline-flex;
		align-items: center;
		gap: var(--space-1);
		font-size: var(--text-sm);
		color: var(--color-text-muted);
	}

	.hint,
	.intro p {
		margin: 0;
		font-size: var(--text-sm);
		color: var(--color-text-muted);
		line-height: 1.5;
	}

	.intro {
		display: flex;
		flex-direction: column;
		gap: var(--space-3);
	}

	.intro p:first-child {
		color: var(--color-text);
	}

	.hint b,
	.stats b {
		color: var(--color-text);
		font-weight: var(--weight-semibold);
	}

	.link {
		display: flex;
		align-items: center;
		gap: var(--space-2);
		padding: var(--space-2) var(--space-2) var(--space-2) var(--space-3);
		border: 1px solid var(--color-border);
		border-radius: var(--radius-md);
		background: var(--color-surface-2);
		min-width: 0;
	}

	.link code {
		flex: 1;
		min-width: 0;
		font-family: var(--font-mono);
		font-size: var(--text-sm);
		color: var(--color-text);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
		user-select: all;
	}

	.link.revealed code {
		white-space: normal;
		word-break: break-all;
	}

	.eye {
		display: inline-grid;
		place-items: center;
		flex: none;
		width: 32px;
		height: 32px;
		padding: 0;
		border: 0;
		border-radius: var(--radius-sm);
		background: transparent;
		color: var(--color-text-muted);
		cursor: pointer;
	}

	.eye:hover {
		background: var(--color-hover);
		color: var(--color-text);
	}

	.eye:focus-visible {
		outline: 2px solid var(--color-accent);
		outline-offset: 1px;
	}

	.actions {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: var(--space-2);
	}

	.warn,
	.err {
		display: flex;
		align-items: flex-start;
		gap: var(--space-2);
		margin: 0;
		padding: var(--space-2) var(--space-3);
		border-radius: var(--radius-md);
		font-size: var(--text-xs);
		line-height: 1.45;
	}

	.warn {
		background: var(--color-warning-soft);
		color: var(--color-text);
	}

	.warn :global(svg),
	.err :global(svg) {
		flex: none;
		margin-top: 2px;
	}

	.warn :global(svg) {
		color: var(--color-warning);
	}

	.err {
		background: var(--color-danger-soft);
		color: var(--color-danger);
	}

	.stats {
		display: flex;
		flex-wrap: wrap;
		gap: var(--space-1) var(--space-4);
		font-size: var(--text-xs);
		color: var(--color-text-subtle);
	}

	.code {
		position: relative;
		display: flex;
		align-items: flex-start;
		gap: var(--space-2);
		padding: var(--space-3);
		border: 1px solid var(--color-border);
		border-radius: var(--radius-md);
		background: var(--color-surface-2);
	}

	.code pre {
		flex: 1;
		min-width: 0;
		margin: 0;
		font-family: var(--font-mono);
		font-size: var(--text-xs);
		color: var(--color-text);
		white-space: pre-wrap;
		word-break: break-all;
	}
</style>
