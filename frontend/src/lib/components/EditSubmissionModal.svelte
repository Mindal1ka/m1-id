<script lang="ts">
	/**
	 * «Змінити здачу» — редагування вже зданої роботи.
	 *
	 * Два режими (визначаються автоматично):
	 *  • m1 — у ДЗ є активне посилання M1 Provider: міняємо вміст ТОГО САМОГО
	 *    посилання (файли / URL / галерея), MyStat не чіпаємо, вчитель одразу
	 *    бачить нове. Є історія версій із поверненням.
	 *  • itstep — пряма здача, статус 2: «Замінити роботу» = видалити здачу і
	 *    здати нову однією дією. Якщо MyStat не прийняв нову версію після
	 *    видалення — вибрані файли й текст лишаються, «Здати ще раз» в один клік.
	 *
	 *  Нотатки: у m1-режимі вміст можна замінити нотаткою (знімок) або
	 *  «Оновити з нотатки» — підтягнути свіжу версію вже зданої нотатки (нова
	 *  версія в історії). У itstep-режимі роботу можна замінити текстом нотатки.
	 */
	import { untrack } from 'svelte';
	import { flip } from 'svelte/animate';
	import { fly } from 'svelte/transition';
	import { cubicOut } from 'svelte/easing';
	import {
		AlertTriangle,
		Clock,
		ExternalLink,
		FileArchive,
		FileText,
		FileUp,
		History,
		Images,
		Link2,
		NotebookPen,
		Paperclip,
		RefreshCw,
		RotateCcw,
		Send,
		X
	} from '@lucide/svelte';
	import {
		api,
		ApiError,
		type HwCard,
		type HwItem,
		type M1LinkEditView,
		type M1LinkVersion
	} from '$lib/api/client';
	import { friendlyError } from '$lib/errors';
	import { safeUrl } from '$lib/sanitize';
	import NotePickList from './notes/NotePickList.svelte';
	import { showToast } from '$lib/stores/toast.svelte';
	import { blurFade, motionOK, pressable, shake, springIn } from '$lib/motion';
	import {
		Badge,
		Button,
		CopyButton,
		Dialog,
		EmptyState,
		ErrorState,
		Input,
		Segmented,
		Skeleton,
		Spinner,
		Switch,
		Textarea,
		confirm
	} from '$lib/ui';

	let {
		open = $bindable(false),
		hw = null,
		card = null,
		account = 0,
		slug = '',
		onclose,
		onchanged
	}: {
		open?: boolean;
		hw?: HwItem | null;
		card?: HwCard | null;
		account?: number;
		/** відкрито з M1LinkModal для конкретного посилання */
		slug?: string;
		onclose?: () => void;
		onchanged?: () => void;
	} = $props();

	const MAX_FILE = 25 * 1024 * 1024;
	const MAX_TOTAL = 60 * 1024 * 1024;
	const MAX_FILES = 50;
	const MEDIA_RE = /\.(png|jpe?g|webp|mp4|webm|zip)$/i;
	const ARM_MS = 3000;

	let link = $state<M1LinkEditView | null>(null);
	let loading = $state(false);
	let loadErr = $state('');
	let err = $state('');
	let errEl = $state<HTMLElement>();

	// вміст заміни
	let source = $state<'file' | 'url' | 'note'>('file');
	// нотатка: m1 — замінити вміст знімком; itstep — замінити роботу текстом
	let noteSel = $state<{ id: number; title: string } | null>(null);
	let itSource = $state<'content' | 'note'>('content');
	let noteBusy = $state(false);
	let picked = $state<File[]>([]);
	let url = $state('');
	let gallery = $state(false);
	let comment = $state('');
	let itLink = $state('');
	let dragging = $state(false);
	let fileInput: HTMLInputElement | null = $state(null);

	// двоетапне підтвердження головної кнопки
	type Phase = 'idle' | 'armed' | 'busy';
	let phase = $state<Phase>('idle');
	let armTimer: ReturnType<typeof setTimeout> | undefined;
	let mainBtn = $state<HTMLElement>();
	// itstep: робота вже знята з перевірки, але нова здача не пройшла
	let resubmitNeeded = $state(false);
	let showHistory = $state(false);
	let galleryBusy = $state(false);
	let restoring = $state(0);

	const hwId = $derived(hw?.id ?? card?.id ?? link?.homework_id ?? 0);
	const status = $derived(card?.status ?? hw?.status ?? 0);
	const essay = $derived(!!(card?.is_essay || hw?.is_essay || card?.kind === 'essay' || hw?.kind === 'essay'));
	const holiday = $derived(!!card?.is_academic_holiday);
	const mode = $derived<'m1' | 'itstep' | 'none'>(
		link && link.active
			? 'm1'
			: resubmitNeeded
				? 'itstep' // робота вже знята з перевірки — лишаємо форму для повтору
			: status === 2 && !holiday && (card?.submission_id ?? true)
				? 'itstep'
				: 'none'
	);
	// посилання живе, але робота не на перевірці (статус 3) — вчитель її не перевіряє
	const notSubmitted = $derived(mode === 'm1' && status === 3);
	const seenTail = $derived(notSubmitted ? ' — не забудьте здати роботу' : ' — вчитель уже бачить нову версію');
	const totalBytes = $derived(picked.reduce((s, f) => s + f.size, 0));
	const mediaPicked = $derived(picked.length > 0 && picked.every((f) => MEDIA_RE.test(f.name)));
	const urlOk = $derived(/^https?:\/\/\S+\.\S+/i.test(url.trim()));
	const itLinkOk = $derived(!itLink.trim() || /^https?:\/\/\S+/i.test(itLink.trim()));
	const canSave = $derived(
		mode === 'm1'
			? source === 'file'
				? picked.length > 0
				: source === 'note'
					? !!noteSel
					: urlOk && url.trim() !== link?.target_url
			: mode === 'itstep'
				? itSource === 'note'
					? !!noteSel
					: (picked.length > 0 || comment.trim() !== '' || itLink.trim() !== '') && itLinkOk
				: false
	);

	// ---------------------------------------------------------------- завантаження
	// ⚠️ Ефект залежить ЛИШЕ від open/account/ідентифікатора: картка ДЗ у батька
	// оновлюється після кожної зміни — без untrack це скидало б вибрані файли.
	let gen = 0;
	const loadKey = $derived(slug || String(hw?.id ?? card?.id ?? 0));
	$effect(() => {
		const isOpen = open;
		const acc = account;
		void loadKey;
		untrack(() => {
			if (isOpen && acc) void load();
			else if (!isOpen) {
				gen++;
				disarm();
			}
		});
	});

	async function load(): Promise<void> {
		const g = ++gen;
		loading = true;
		loadErr = '';
		err = '';
		resubmitNeeded = false;
		picked = [];
		url = '';
		itLink = '';
		noteSel = null;
		itSource = 'content';
		comment = card?.answer_text ?? '';
		try {
			const res = slug
				? await api.linkEdit(slug)
				: hwId
					? (await api.linkByHomework(account, hwId)).link
					: null;
			if (g !== gen) return;
			link = res;
			gallery = !!res?.gallery;
			source = res?.kind === 'url' ? 'url' : res?.kind === 'note' ? 'note' : 'file';
		} catch (e) {
			if (g !== gen) return;
			link = null;
			// без посилання (itstep) модалка все одно працює; помилку показуємо лише в m1-сценарії
			// помилку показуємо завжди: «немає посилання» — це лише успішна відповідь
			// {link: null}; інакше збій мережі тихо перемкнув би на руйнівну «Замінити роботу»
			loadErr = friendlyError(e);
		} finally {
			if (g === gen) loading = false;
		}
	}

	$effect(() => {
		if (err && errEl) shake(errEl);
	});
	$effect(() => () => clearTimeout(armTimer));

	// ---------------------------------------------------------------- файли
	function addFiles(list: FileList | null): void {
		if (!list) return;
		err = '';
		const next = [...picked];
		for (const f of Array.from(list)) {
			if (f.size > MAX_FILE) {
				err = `«${f.name}» завеликий — ліміт 25 МБ на файл.`;
				continue;
			}
			if (next.some((x) => x.name === f.name && x.size === f.size)) continue;
			next.push(f);
		}
		if (next.length > MAX_FILES) {
			err = 'Не більше 50 файлів за раз.';
			next.length = MAX_FILES;
		}
		if (next.reduce((s, f) => s + f.size, 0) > MAX_TOTAL) {
			err = 'Разом файли завеликі — ліміт 60 МБ.';
			return;
		}
		picked = next;
		disarm();
	}

	function removePicked(i: number): void {
		picked = picked.filter((_, j) => j !== i);
		disarm();
	}

	function fmtSize(n: number): string {
		if (!n) return '';
		if (n < 1024) return `${n} Б`;
		if (n < 1024 * 1024) return `${Math.round(n / 1024)} КБ`;
		return `${(n / 1024 / 1024).toFixed(1)} МБ`;
	}

	function fmtDate(s: string | null | undefined): string {
		if (!s) return '—';
		const d = new Date(s);
		return Number.isNaN(d.getTime())
			? s
			: d.toLocaleString('uk-UA', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
	}

	const SOURCE_LABEL: Record<string, string> = {
		submit: 'Початкова здача',
		file: 'Файли',
		url: 'Посилання',
		note: 'Нотатка',
		restore: 'Повернення'
	};

	// ---------------------------------------------------------------- підтвердження
	function disarm(): void {
		clearTimeout(armTimer);
		if (phase === 'armed') phase = 'idle';
	}

	function onMainClick(): void {
		if (phase === 'busy' || !canSave) return;
		if (phase === 'idle') {
			phase = 'armed';
			clearTimeout(armTimer);
			armTimer = setTimeout(() => {
				if (phase === 'armed') phase = 'idle';
			}, ARM_MS);
			return;
		}
		clearTimeout(armTimer);
		void (mode === 'm1' ? saveLink() : replaceItstep());
	}

	// клік поза кнопкою, що чекає підтвердження, скасовує його
	$effect(() => {
		if (phase !== 'armed') return;
		const onDown = (e: PointerEvent): void => {
			const t = e.target as Node | null;
			if (t && mainBtn?.contains(t)) return;
			disarm();
		};
		window.addEventListener('pointerdown', onDown, true);
		return () => window.removeEventListener('pointerdown', onDown, true);
	});

	// ---------------------------------------------------------------- дії: M1 Provider
	async function saveLink(): Promise<void> {
		if (!link) return;
		phase = 'busy';
		err = '';
		try {
			const res =
				source === 'file'
					? await api.replaceLinkFiles(link.slug, picked, {
							gallery: mediaPicked ? gallery : false,
							accountSeq: undefined
						})
					: source === 'note' && noteSel
						? await api.linkFromNote(link.slug, noteSel.id)
						: await api.replaceLinkUrl(link.slug, url.trim());
			link = res;
			gallery = res.gallery;
			picked = [];
			url = '';
			noteSel = null;
			showToast(
				res.unchanged
					? 'Нотатка не змінилась'
					: res.gallery_unsupported
						? 'Здачу оновлено. Галерея для цих файлів недоступна — вчитель їх завантажить.'
						: `Здачу оновлено${seenTail}`,
				4000,
				'success'
			);
			onchanged?.();
		} catch (e) {
			err = friendlyError(e);
		} finally {
			phase = 'idle';
		}
	}

	/** «Оновити з нотатки»: свіжа версія ТІЄЇ Ж нотатки — новою версією посилання. */
	async function refreshFromNote(): Promise<void> {
		if (!link || noteBusy || phase === 'busy') return;
		const ok = await confirm({
			title: 'Оновити з нотатки?',
			message: `Вчитель побачить поточну версію нотатки «${link.note?.title || link.current_label || 'Без назви'}». Попередня лишиться в історії.`,
			confirmText: 'Оновити'
		});
		if (!ok || !link) return;
		noteBusy = true;
		err = '';
		try {
			const res = await api.linkFromNote(link.slug);
			link = res;
			showToast(
				res.unchanged
					? 'Нотатка не змінилась'
					: `Оновлено з нотатки${seenTail}`,
				4000,
				'success'
			);
			if (!res.unchanged) onchanged?.();
		} catch (e) {
			err = friendlyError(e);
		} finally {
			noteBusy = false;
		}
	}

	async function toggleGallery(on: boolean): Promise<void> {
		if (!link || galleryBusy) return;
		galleryBusy = true;
		err = '';
		try {
			link = await api.setLinkGallery(link.slug, on);
			gallery = link.gallery;
			showToast(on ? 'Вчитель побачить галерею в браузері' : 'Відкриття — звичайне завантаження', 3000, 'success');
			onchanged?.();
		} catch (e) {
			err = friendlyError(e);
			gallery = !!link?.gallery;
		} finally {
			galleryBusy = false;
		}
	}

	async function restore(v: M1LinkVersion): Promise<void> {
		if (!link || restoring) return;
		const ok = await confirm({
			title: `Повернути версію ${v.version}?`,
			message: `Вчитель знову побачить «${v.label || v.target_url}». Поточна версія лишиться в історії.`,
			confirmText: 'Повернути'
		});
		if (!ok || !link) return;
		restoring = v.version;
		err = '';
		try {
			link = await api.restoreLinkVersion(link.slug, v.version);
			gallery = link.gallery;
			showToast(`Повернуто версію ${v.version}`, 3000, 'success');
			onchanged?.();
		} catch (e) {
			err = friendlyError(e);
		} finally {
			restoring = 0;
		}
	}

	// ---------------------------------------------------------------- дії: itstep
	async function replaceItstep(): Promise<void> {
		if (!hwId) return;
		phase = 'busy';
		err = '';
		try {
			if (itSource === 'note' && noteSel) {
				await api.replaceSubmission(account, hwId, comment, [], { note_id: noteSel.id });
			} else {
				await api.replaceSubmission(account, hwId, comment, picked, { link: itLink.trim() || undefined });
			}
			showToast('Роботу замінено — вона знову на перевірці', 4000, 'success');
			onchanged?.();
			close();
		} catch (e) {
			if (e instanceof ApiError && e.code === 'hw_replace_resubmit_required') {
				// робота вже знята з перевірки: вміст лишаємо, пропонуємо здати ще раз
				resubmitNeeded = true;
				onchanged?.();
			}
			err = friendlyError(e);
		} finally {
			phase = 'idle';
		}
	}

	async function resubmit(): Promise<void> {
		if (!hwId || phase === 'busy') return;
		phase = 'busy';
		err = '';
		try {
			if (itSource === 'note' && noteSel) {
				await api.submitHomework(account, hwId, comment, [], { note_id: noteSel.id, provider: 'itstep' });
			} else {
				await api.submitHomework(account, hwId, comment, picked, { link: itLink.trim() || undefined });
			}
			resubmitNeeded = false;
			showToast('Роботу здано повторно', 4000, 'success');
			onchanged?.();
			close();
		} catch (e) {
			err = friendlyError(e);
		} finally {
			phase = 'idle';
		}
	}

	function close(): void {
		if (phase === 'busy') return;
		open = false;
		onclose?.();
	}

	const mainLabel = $derived(
		phase === 'busy'
			? mode === 'm1'
				? 'Оновлюю…'
				: 'Замінюю…'
			: phase === 'armed'
				? mode === 'm1'
					? 'Точно замінити?'
					: 'Точно замінити роботу?'
				: mode === 'm1'
					? 'Замінити вміст'
					: 'Замінити роботу'
	);
</script>

<Dialog
	bind:open
	onclose={() => onclose?.()}
	size="md"
	dismissible={phase !== 'busy'}
	title={mode === 'itstep' ? 'Замінити роботу' : 'Змінити здачу'}
	description={mode === 'itstep'
		? 'Поточна здача буде знята з перевірки і замінена новою — однією дією.'
		: 'Вчитель відкриває те саме посилання — нова версія з’явиться в нього одразу, без MyStat.'}
>
	<div class="body">
		{#if loading}
			<Skeleton height={92} radius="var(--radius-md)" />
			<Skeleton height={140} radius="var(--radius-md)" />
		{:else if loadErr}
			<ErrorState title="Не вдалося завантажити здачу" description={loadErr} onretry={() => void load()} />
		{:else if mode === 'none'}
			<EmptyState
				icon={FileText}
				title="Змінити здачу зараз не можна"
				description={holiday
					? 'В академвідпустці здачі не змінюються.'
					: status === 1
						? 'Роботу вже перевірено. Скористайтеся «Перездати».'
						: 'Робота не на перевірці — просто здайте її.'}
			/>
		{:else}
			{#if notSubmitted}
			<div class="note warn" in:blurFade={{ y: 4 }}>
				<AlertTriangle size={16} />
				<span>Роботу не здано на перевірку — після зміни її треба здати ще раз (кнопка «Здати»).</span>
			</div>
		{/if}
		{#if mode === 'm1' && status === 1}
				<div class="note warn" in:blurFade={{ y: 4 }}>
					<AlertTriangle size={16} />
					<span>Викладач уже оцінив цю роботу. Нову версію він побачить, лише якщо відкриє посилання знову — оцінка сама не зміниться.</span>
				</div>
			{/if}

			{#if mode === 'm1' && link}
				<!-- що зараз здано -->
				<section class="current" in:springIn={{ start: 0.97, duration: 420, y: 8 }}>
					<div class="cur-head">
						<span class="cur-ico">
							{#if link.kind === 'url'}<Link2 size={18} />{:else if link.kind === 'note'}<NotebookPen size={18} />{:else if /\.zip$/i.test(link.current_label)}<FileArchive size={18} />{:else}<FileText size={18} />{/if}
						</span>
						<div class="cur-txt">
							<small>Зараз здано</small>
							<b title={link.current_label}>{link.current_label || '—'}</b>
							<small class="faint">
								{link.kind === 'url' ? 'Посилання' : link.kind === 'note' ? 'Нотатка (знімок)' : 'Файл'}{link.kind === 'note' && link.note?.attachments ? ` · файлів: ${link.note.attachments}` : ''}{link.current_size ? ` · ${fmtSize(link.current_size)}` : ''} · оновлено {fmtDate(link.updated_at)}
							</small>
						</div>
					</div>
					<div class="cur-actions">
						<Button variant="secondary" size="sm" icon={ExternalLink}
							href={safeUrl(link.url)} target="_blank" rel="noopener noreferrer">Як бачить вчитель</Button>
						<CopyButton text={link.url} variant="button" label="Копіювати" size="sm" />
						{#if link.kind === 'note'}
							<Button variant="secondary" size="sm" icon={RefreshCw} loading={noteBusy}
								disabled={noteBusy || phase === 'busy'} onclick={() => void refreshFromNote()}>Оновити з нотатки</Button>
						{/if}
						{#if link.kind === 'file' && link.gallery_possible}
							<label class="g-toggle">
								<Switch checked={link.gallery} disabled={galleryBusy} label="Галерея в браузері"
									onchange={(v) => void toggleGallery(v)} />
								<span><Images size={14} /> Галерея</span>
							</label>
						{/if}
					</div>
				</section>

				<Segmented
					block
					size="sm"
					aria-label="Чим замінити"
					items={[
						{ value: 'file', label: 'Файли', icon: Paperclip },
						{ value: 'url', label: 'Посилання', icon: Link2 },
						{ value: 'note', label: 'Нотатка', icon: NotebookPen }
					]}
					bind:value={source}
					onchange={() => disarm()}
				/>
			{/if}

			{#if mode === 'itstep' && !resubmitNeeded}
				<Segmented
					block
					size="sm"
					aria-label="Чим замінити"
					items={[
						{ value: 'content', label: essay ? 'Текст' : 'Текст і файли', icon: Paperclip },
						{ value: 'note', label: 'Нотатка', icon: NotebookPen }
					]}
					bind:value={itSource}
					onchange={() => disarm()}
				/>
			{/if}

			{#if (mode === 'm1' && source === 'note') || (mode === 'itstep' && itSource === 'note')}
				<div in:blurFade={{ y: 6 }}>
					<NotePickList selected={noteSel?.id ?? null}
						onpick={(n) => {
							noteSel = { id: n.id, title: n.title };
							disarm();
						}} />
				</div>
				<p class="hint"><NotebookPen size={13} />
					{#if mode === 'm1'}
						{noteSel
							? `Вчитель побачить знімок нотатки «${noteSel.title || 'Без назви'}» — оформлену сторінку з файлами.`
							: 'Оберіть нотатку — вчитель побачить її оформленою сторінкою (знімок на цей момент).'}
					{:else}
						{noteSel
							? `Роботу буде замінено текстом нотатки «${noteSel.title || 'Без назви'}»; файли з неї — посиланнями в кінці.`
							: 'Оберіть нотатку — її текст піде в MyStat замість поточної роботи.'}
					{/if}
				</p>
			{/if}

			{#if mode === 'itstep'}
				{#if resubmitNeeded}
					<div class="note danger" in:blurFade={{ y: 4 }}>
						<AlertTriangle size={16} />
						<span>Роботу знято з перевірки, але MyStat не прийняв нову версію. Файли й текст збережено — здайте ще раз.</span>
					</div>
				{:else}
					<div class="note info">
						<RefreshCw size={16} />
						<span>Дата здачі оновиться. {card?.answer_files?.length ? `Зараз здано файлів: ${card.answer_files.length}.` : ''}</span>
					</div>
				{/if}
				<label class="lbl" for="es-comment">{itSource === 'note' ? 'Коментар перед текстом нотатки' : essay ? 'Відповідь (есе)' : 'Коментар / відповідь текстом'}</label>
				<Textarea id="es-comment" bind:value={comment} rows={essay ? 6 : 3} autoresize maxRows={12}
					placeholder={essay ? 'Текст есе…' : 'Необов’язково'} oninput={() => disarm()} />
			{/if}

			{#if (mode === 'm1' && source === 'file') || (mode === 'itstep' && !essay && itSource !== 'note')}
				<div
					class="drop"
					class:dragging
					class:has-files={picked.length}
					role="button"
					tabindex="0"
					onclick={() => fileInput?.click()}
					onkeydown={(e) => e.key === 'Enter' && fileInput?.click()}
					ondragover={(e) => {
						e.preventDefault();
						dragging = true;
					}}
					ondragleave={() => (dragging = false)}
					ondrop={(e) => {
						e.preventDefault();
						dragging = false;
						addFiles(e.dataTransfer?.files ?? null);
					}}
				>
					<input type="file" multiple hidden bind:this={fileInput}
						onchange={(e) => {
							addFiles((e.currentTarget as HTMLInputElement).files);
							(e.currentTarget as HTMLInputElement).value = '';
						}} />
					<span class="d-ico"><FileUp size={22} /></span>
					<span>{picked.length ? `Обрано: ${picked.length} — додати ще` : 'Нові файли замість поточних'}</span>
					<small>клікніть або перетягніть · до 25 МБ кожен, 60 МБ разом</small>
				</div>

				{#each picked as f, i (f)}
					<div class="f-row" animate:flip={{ duration: 300, easing: cubicOut }}
						in:fly={{ x: -18, duration: motionOK() ? 320 : 0, easing: cubicOut }}>
						<Paperclip size={14} />
						<span class="f-name">{f.name}</span>
						<span class="faint small">{fmtSize(f.size)}</span>
						<button class="x" type="button" onclick={() => removePicked(i)} aria-label="Прибрати файл">
							<X size={14} />
						</button>
					</div>
				{/each}

				{#if picked.length > 1}
					<p class="hint"><FileArchive size={13} /> Файли буде запаковано в один .zip ({fmtSize(totalBytes)}).</p>
				{/if}
				{#if mode === 'm1' && mediaPicked}
					<label class="g-row" in:blurFade={{ y: 4 }}>
						<Switch bind:checked={gallery} label="Відкривати в браузері" />
						<span>
							<b>Відкривати в браузері</b>
							<small>Вчитель побачить фото/відео галереєю, без завантаження.</small>
						</span>
					</label>
				{/if}
			{/if}

			{#if mode === 'm1' && source === 'url'}
				<Input bind:value={url} icon={Link2} placeholder="https://…" spellcheck={false}
					aria-label="Нове посилання" invalid={!!url.trim() && !urlOk} oninput={() => disarm()} />
				<p class="hint">Google Drive, GitHub, Figma, Canva… Вчитель потрапить туди за тим самим коротким посиланням.</p>
			{/if}

			{#if mode === 'itstep' && !essay && itSource !== 'note'}
				<Input bind:value={itLink} icon={Link2} placeholder="Посилання на рішення (необов’язково)"
					spellcheck={false} aria-label="Посилання на рішення" invalid={!itLinkOk} oninput={() => disarm()} />
			{/if}

			{#if err}
				<p class="f-err" bind:this={errEl} in:blurFade={{ y: 4 }}><AlertTriangle size={16} /> {err}</p>
			{/if}

			{#if mode === 'm1' && link && link.history.length > 1}
				<button class="hist-toggle" type="button" use:pressable={{ scale: 0.98 }}
					onclick={() => (showHistory = !showHistory)} aria-expanded={showHistory}>
					<History size={15} />
					<span>Історія версій</span>
					<Badge size="sm">{link.history.length}</Badge>
				</button>
				{#if showHistory}
					<ul class="hist" in:blurFade={{ y: 6 }}>
						{#each link.history as v, i (v.version)}
							<li class:cur={v.current}
								in:springIn|global={{ delay: Math.min(i, 8) * 40, start: 0.96, duration: 380, y: 8 }}>
								<span class="v-no">v{v.version}</span>
								<span class="v-main">
									<span class="v-lbl" title={v.kind === 'note' ? v.label : v.target_url}>
										{#if v.kind === 'url'}<Link2 size={13} />{:else if v.kind === 'note'}<NotebookPen size={13} />{:else}<FileText size={13} />{/if}
										{v.label || (v.kind === 'note' ? 'Нотатка' : v.target_url) || '—'}
									</span>
									<small class="faint">
										<Clock size={11} /> {fmtDate(v.created_at)} · {SOURCE_LABEL[v.source] ?? v.source}{v.restored_from ? ` v${v.restored_from}` : ''}{v.gallery ? ' · галерея' : ''}
									</small>
								</span>
								{#if v.current}
									<Badge tone="success" size="sm">Поточна</Badge>
								{:else}
									<Button variant="ghost" size="sm" icon={RotateCcw} loading={restoring === v.version}
										disabled={!!restoring || phase === 'busy'} onclick={() => void restore(v)}>Повернути</Button>
								{/if}
							</li>
						{/each}
					</ul>
				{/if}
			{/if}
		{/if}
	</div>

	{#snippet footer()}
		<div class="foot">
			<Button variant="ghost" onclick={close} disabled={phase === 'busy'}>Закрити</Button>
			{#if !loading && !loadErr && mode !== 'none'}
				{#if resubmitNeeded}
					<button class="btn-main" type="button" use:pressable disabled={phase === 'busy'} onclick={() => void resubmit()}>
						{#if phase === 'busy'}<Spinner size={16} label="Здаю" />{:else}<Send size={16} />{/if}
						<span>{phase === 'busy' ? 'Здаю…' : 'Здати ще раз'}</span>
					</button>
				{:else}
					<button
						bind:this={mainBtn}
						class="btn-main armable"
						class:armed={phase === 'armed'}
						class:busy={phase === 'busy'}
						type="button"
						use:pressable
						disabled={!canSave || phase === 'busy'}
						aria-busy={phase === 'busy'}
						onclick={onMainClick}
					>
						{#if phase === 'armed'}<span class="fill" aria-hidden="true"></span>{/if}
						{#if phase === 'busy'}<Spinner size={16} label="Зачекайте" />{:else}<RefreshCw size={16} />{/if}
						{#key phase}<span class="lbl-b" in:blurFade={{ duration: 220, amount: 4, y: 5 }}>{mainLabel}</span>{/key}
					</button>
				{/if}
			{/if}
		</div>
	{/snippet}
</Dialog>

<style>
	.body {
		display: flex;
		flex-direction: column;
		gap: var(--space-3);
	}

	.note {
		display: flex;
		align-items: flex-start;
		gap: var(--space-2);
		padding: var(--space-2) var(--space-3);
		border-radius: var(--radius-sm);
		font-size: var(--text-sm);
		line-height: 1.45;
	}
	.note :global(svg) { flex-shrink: 0; margin-top: 2px; }
	.note.warn { background: var(--color-warning-soft); color: var(--color-warning); }
	.note.danger { background: var(--color-danger-soft); color: var(--color-danger); }
	.note.info { background: var(--color-surface-2); color: var(--color-text-subtle); }

	.current {
		display: flex;
		flex-direction: column;
		gap: var(--space-3);
		padding: var(--space-3) var(--space-4);
		border: 1px solid var(--color-border);
		border-radius: var(--radius-md);
		background: var(--color-surface-2);
	}
	.cur-head { display: flex; align-items: center; gap: var(--space-3); min-width: 0; }
	.cur-ico {
		display: grid;
		place-items: center;
		width: 38px;
		height: 38px;
		flex-shrink: 0;
		border-radius: 12px;
		background: color-mix(in srgb, var(--accent) 14%, transparent);
		color: var(--accent);
	}
	.cur-txt { display: flex; flex-direction: column; min-width: 0; }
	.cur-txt small { font-size: var(--text-xs); color: var(--color-text-subtle); }
	.cur-txt b {
		font-size: var(--text-sm);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.cur-actions { display: flex; align-items: center; flex-wrap: wrap; gap: var(--space-2); }
	.g-toggle {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		margin-left: auto;
		font-size: var(--text-sm);
		color: var(--color-text-subtle);
		cursor: pointer;
	}
	.g-toggle span { display: inline-flex; align-items: center; gap: 4px; }

	.lbl { font-size: var(--text-xs); color: var(--color-text-subtle); margin-bottom: -6px; }

	.drop {
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 4px;
		padding: 20px 14px;
		border: 1.5px dashed var(--glass-border, var(--color-border));
		border-radius: var(--radius-md);
		color: var(--text-dim, var(--color-text-subtle));
		cursor: pointer;
		text-align: center;
		transition: border-color 0.15s ease, background 0.15s ease, color 0.15s ease,
			transform 420ms var(--ease-spring), box-shadow 320ms var(--ease-out);
	}
	.drop:hover,
	.drop.dragging {
		border-color: var(--accent);
		color: var(--accent);
		background: color-mix(in srgb, var(--accent) 6%, transparent);
	}
	.drop.dragging {
		transform: scale(1.01);
		box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent) 18%, transparent);
	}
	.drop.has-files { padding: 12px; }
	.drop small { color: var(--text-faint, var(--color-text-subtle)); }
	.d-ico { display: grid; }

	.f-row {
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 7px 10px;
		border: 1px solid var(--glass-border, var(--color-border));
		border-radius: var(--radius-sm);
		background: var(--surface-2, var(--color-surface-2));
		font-size: var(--text-sm);
	}
	.f-name { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.x {
		display: grid;
		place-items: center;
		padding: 4px;
		border: none;
		border-radius: 8px;
		background: none;
		color: var(--color-text-subtle);
		cursor: pointer;
	}
	.x:hover { color: var(--color-danger); background: var(--color-danger-soft); }

	.hint {
		display: flex;
		align-items: center;
		gap: 6px;
		margin: -4px 0 0;
		font-size: var(--text-xs);
		color: var(--color-text-subtle);
	}

	.g-row {
		display: flex;
		align-items: center;
		gap: var(--space-3);
		padding: var(--space-2) var(--space-3);
		border-radius: var(--radius-sm);
		background: var(--color-surface-2);
		cursor: pointer;
	}
	.g-row span { display: flex; flex-direction: column; }
	.g-row b { font-size: var(--text-sm); }
	.g-row small { font-size: var(--text-xs); color: var(--color-text-subtle); }

	.faint { color: var(--color-text-subtle); }
	.small { font-size: var(--text-xs); }

	.f-err {
		display: flex;
		align-items: center;
		gap: var(--space-2);
		margin: 0;
		padding: var(--space-2) var(--space-3);
		border-radius: var(--radius-sm);
		background: var(--color-danger-soft);
		color: var(--color-danger);
		font-size: var(--text-sm);
	}

	.hist-toggle {
		display: flex;
		align-items: center;
		gap: var(--space-2);
		padding: var(--space-2) 0;
		border: none;
		background: none;
		color: var(--color-text-subtle);
		font: inherit;
		font-size: var(--text-sm);
		cursor: pointer;
	}
	.hist-toggle:hover { color: var(--accent); }

	.hist {
		display: flex;
		flex-direction: column;
		gap: 6px;
		margin: 0;
		padding: 0;
		list-style: none;
	}
	.hist li {
		display: flex;
		align-items: center;
		gap: var(--space-2);
		padding: 8px 10px;
		border: 1px solid var(--color-border);
		border-radius: var(--radius-sm);
		background: var(--color-surface);
	}
	.hist li.cur { border-color: color-mix(in srgb, var(--success) 45%, transparent); }
	.v-no {
		flex-shrink: 0;
		min-width: 30px;
		font-size: var(--text-xs);
		font-weight: 700;
		color: var(--accent);
	}
	.v-main { display: flex; flex-direction: column; flex: 1; min-width: 0; }
	.v-lbl {
		display: flex;
		align-items: center;
		gap: 5px;
		font-size: var(--text-sm);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.v-main small { display: inline-flex; align-items: center; gap: 4px; font-size: var(--text-xs); }

	.foot { display: flex; justify-content: flex-end; gap: var(--space-2); flex-wrap: wrap; width: 100%; }

	.btn-main {
		position: relative;
		display: inline-flex;
		align-items: center;
		gap: 8px;
		padding: 9px 16px;
		border: 1px solid transparent;
		border-radius: var(--radius-sm, 10px);
		background: var(--accent);
		color: #fff;
		font: inherit;
		font-weight: 600;
		cursor: pointer;
		overflow: hidden;
		transition: filter 0.15s ease, opacity 0.15s ease;
	}
	.btn-main:hover:not(:disabled) { filter: brightness(1.08); }
	.btn-main:disabled { opacity: 0.5; cursor: not-allowed; }
	.btn-main > :global(*):not(.fill) { position: relative; }

	/* двоетапне підтвердження — як «Видалити з перевірки» у картці ДЗ */
	.btn-main.armable::before {
		content: '';
		position: absolute;
		inset: 0;
		background: var(--danger);
		opacity: 0;
		transition: opacity 260ms var(--ease-out);
	}
	.btn-main.armed::before,
	.btn-main.busy::before { opacity: 1; }
	.btn-main.armed { animation: es-arm 420ms var(--ease-spring); }
	.btn-main.busy { cursor: progress; }
	.btn-main.busy:disabled { opacity: 1; }
	.fill {
		position: absolute;
		left: 0;
		right: 0;
		bottom: 0;
		height: 3px;
		background: rgba(255, 255, 255, 0.7);
		transform-origin: left center;
		animation: es-drain 3000ms linear forwards;
		pointer-events: none;
	}
	.lbl-b { display: inline-block; }
	@keyframes es-drain { from { transform: scaleX(1); } to { transform: scaleX(0); } }
	@keyframes es-arm {
		0% { transform: scale(1); }
		40% { transform: scale(1.04); }
		100% { transform: scale(1); }
	}
	:global(html[data-anim='off']) .btn-main.armed { animation: none; }
	:global(html[data-anim='off']) .btn-main.armable::before { transition: none; }
</style>
