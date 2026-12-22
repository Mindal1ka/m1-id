/** Перекладач помилок на людську мову.
 *  Користувач бачить короткі фрази — жодних шляхів, URL і «запустіть start.bat». */
import { ApiError } from '$lib/api/client';

const MAP: Record<string, string> = {
	// мережа / сервер
	network: 'Немає з’єднання. Перевірте інтернет і спробуйте ще раз.',
	network_error: 'Немає з’єднання. Перевірте інтернет і спробуйте ще раз.',
	timeout: 'Сервер відповідає надто довго. Спробуйте ще раз.',

	// сесія M1 ID
	not_authenticated: 'Сесія завершилась. Увійдіть знову.',
	invalid_token: 'Сесія завершилась. Увійдіть знову.',
	refresh_invalid: 'Сесія завершилась. Увійдіть знову.',
	user_not_found: 'Сесія завершилась. Увійдіть знову.',

	// акаунти MyStat
	account_needs_relogin: 'Потрібно повторно увійти в MyStat.',
	mystat_invalid_credentials: 'Невірний логін або пароль MyStat.',
	mystat_unavailable: 'MyStat тимчасово недоступний. Спробуйте пізніше.',
	relative_not_supported: 'Батьківські акаунти MyStat поки не підтримуються. Увійдіть акаунтом студента.',
	admin_not_supported: 'Акаунти співробітників MyStat не підтримуються. Увійдіть акаунтом студента.',
	reference_unavailable: 'MyStat зараз не видає довідку для цього акаунта.',
	club_already_active: 'Абонемент у цей клуб уже активний.',
	clubs_disabled: 'Клуби тимчасово вимкнені.',
	sync_already_running: 'Синхронізація вже виконується.',
	snapshot_not_found: 'Даних за цей період ще немає.',
	account_not_found: 'Акаунт не знайдено.',

	// реєстрація / вхід M1 ID
	username_taken: 'Таке ім’я користувача вже зайняте.',
	email_taken: 'Цей email вже зареєстрований.',
	invalid_credentials: 'Невірний логін або пароль.',
	invalid_email_format: 'Некоректний email.',
	disposable_email: 'Одноразові email-адреси не підтримуються.',
	email_domain_not_found: 'Такий email не існує.',
	email_domain_unreachable: 'Цей email не приймає листи.',
	rate_limited: 'Занадто часто. Зачекайте хвилину.',

	qr_expired: 'QR застарів. Оновіть його на сторінці входу.',
	qr_wrong_code: 'Хибний код — запит відхилено задля безпеки.',

	// інше
	unknown_endpoint: 'Функція поки недоступна.',

	// здача домашки (M4e)
	hw_file_required: 'Додайте хоча б один файл або опишіть рішення текстом.',
	hw_file_too_large: 'Файл завеликий — ліміт 25 МБ.',
	hw_submit_rejected: 'MyStat не прийняв роботу. Можливо, минув дедлайн.',
	hw_nothing_to_delete: 'Видалити можна лише роботу, що чекає на перевірку.',
	hw_academic_holiday: 'В академвідпустці здавати й видаляти роботи не можна.',
	hw_under_review: 'Робота вже на перевірці — спершу видаліть її з перевірки.',
	hw_retake_required: 'Робота вже перевірена — скористайтеся «Перездати».',
	hw_retake_unavailable: 'Есе перездати не можна.',
	hw_essay_text_only: 'Есе здається лише текстом, без файлів і посилань.',

	// зміна здачі після здачі
	hw_too_many_files: 'Забагато файлів — не більше 50 за раз.',
	hw_payload_too_large: 'Файли завеликі разом — ліміт 60 МБ.',
	hw_link_invalid: 'Посилання має починатися з http:// або https://.',
	hw_zip_required: 'Кілька файлів можна здати лише одним архівом.',
	hw_replace_checked: 'Роботу вже перевірено — замінити її не можна, лише перездати.',
	hw_replace_not_submitted: 'Робота не на перевірці — просто здайте її.',
	hw_replace_resubmit_required:
		'Роботу знято з перевірки, але MyStat не прийняв нову версію. Здайте її ще раз.',
	file_required: 'Файл порожній — оберіть інший.',
	link_not_found: 'Посилання не знайдено.',
	link_inactive: 'Посилання вилучено — змінити його вже не можна.',
	link_invalid: 'Потрібна публічна адреса http(s) — локальні й приватні не підходять.',
	link_replace_one_source: 'Оберіть щось одне: файли або посилання.',
	link_gallery_unsupported: 'Галерея працює лише для фото й відео (png, jpg, webp, mp4, webm).',
	link_version_not_found: 'Такої версії вже немає в історії.',

	// здача нотатки як ДЗ
	note_not_found: 'Нотатку не знайдено — можливо, її видалено.',
	note_empty: 'Нотатка порожня — нема чого здавати.',
	note_too_large: 'Нотатка завелика — ліміт 1 МБ тексту.',
	hw_note_exclusive: 'Нотатку здають окремо — без файлів і посилань.',
	hw_essay_note_m1: 'Есе здається лише текстом — оберіть «Напряму в MyStat».',
	hw_note_replace_m1: 'Для здачі через M1 Provider скористайтеся «Оновити з нотатки».',
	link_note_required: 'Оберіть нотатку, якою замінити вміст.'
};

export function friendlyError(ex: unknown): string {
	if (ex instanceof ApiError) {
		if (ex.code && MAP[ex.code]) return MAP[ex.code];
		if (ex.status === 401) return 'Сесія завершилась. Увійдіть знову.';
		if (ex.status === 403) return 'Недостатньо прав для цієї дії.';
		if (ex.status === 404) return 'Нічого не знайдено.';
		if (ex.status === 429) return 'Занадто часто. Зачекайте хвилину.';
		if (ex.status === 422) return 'Перевірте правильність заповнення полів.';
		if (ex.status >= 500) return 'Помилка сервера. Спробуйте пізніше.';
	}
	return 'Щось пішло не так. Спробуйте ще раз.';
}

/** Мережева помилка (офлайн / таймаут / бекенд недоступний): про це вже
 *  повідомляє StaleBanner, тож великі ErrorState на вкладках не потрібні. */
export function isNetworkError(ex: unknown): boolean {
	if (ex instanceof ApiError) {
		return ex.code === 'network' || ex.code === 'network_error' || ex.code === 'timeout' || (ex.status === 0 && !ex.code);
	}
	// Сирий збій fetch(): браузери кидають TypeError з типовим повідомленням
	// («Failed to fetch» / «NetworkError…» / «Load failed» / «Network request failed»).
	// Решта TypeError — це баги коду, а не відсутність мережі.
	if (ex instanceof TypeError) {
		return /failed to fetch|networkerror|network request failed|load failed|fetch failed/i.test(ex.message);
	}
	return false;
}

/** Спокійний підпис порожнього стану, коли даних немає, а ми офлайн. */
export const OFFLINE_EMPTY = 'Немає даних офлайн';
