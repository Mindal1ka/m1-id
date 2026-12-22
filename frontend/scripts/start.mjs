/**
 * M1 ID frontend — нативний лаунчер (заміна start_host_frontend.bat).
 *
 *   node scripts/start.mjs prepare [build]   npm ci (якщо нема локального vite або змінився вміст
 *                                            package-lock.json) + збірка, лише коли build/ застарів;
 *                                            це pre_start для M1 Control
 *   node scripts/start.mjs [start] [build]   prepare + node scripts/serve.mjs (порт 4173)
 *
 * «build» — примусова перезбірка. Інакше build/ перезбирається, якщо нема
 * build/index.html чи build/version.json, або будь-який src/**\/*.svelte|ts|css
 * новіший за build/index.html (реліз несе лише вихідники — після розпаковки
 * build/ МАЄ перезібратися тут, а не віддаватися старим).
 * Запуск — з будь-якої теки.
 */
import { spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
process.chdir(ROOT);

const args = process.argv.slice(2);
const mode = args.find((a) => a === 'prepare' || a === 'start') ?? 'start';
const force = args.includes('build');

const say = (m) => console.log(`[M1 ID] ${m}`);
const fail = (m) => {
	console.error(`[ERROR] ${m}`);
	process.exit(1);
};

// npm — нативно через npm-cli.js поруч із node.exe (без npm.cmd і cmd.exe)
const NPM = join(dirname(process.execPath), 'node_modules', 'npm', 'bin', 'npm-cli.js');
const npm = (...a) => {
	if (!existsSync(NPM)) fail(`npm not found: ${NPM}`);
	return spawnSync(process.execPath, [NPM, ...a], { stdio: 'inherit' }).status;
};

const mtime = (p) => statSync(p).mtimeMs;

function srcNewerThan(t, dir = 'src') {
	for (const e of readdirSync(dir, { withFileTypes: true })) {
		const p = join(dir, e.name);
		if (e.isDirectory()) {
			if (srcNewerThan(t, p)) return true;
		} else if (/\.(svelte|ts|css)$/i.test(e.name) && mtime(p) > t) return true;
	}
	return false;
}

function prepare() {
	// локальний vite обовʼязковий: у PATH може бути чужий «vite» (pip має
	// однойменний SSG), тому глобальному НІКОЛИ не довіряємо
	const vite = join('node_modules', '.bin', process.platform === 'win32' ? 'vite.cmd' : 'vite');
	// хеш package-lock.json, з яким востаннє пройшов npm ci; наявний node_modules
	// без штампа «усиновлюємо» (не перевстановлюємо без потреби)
	const stampFile = join('node_modules', '.m1-lock.sha256');
	const lockHash = createHash('sha256').update(readFileSync('package-lock.json')).digest('hex');
	if (existsSync(vite) && !existsSync(stampFile)) writeFileSync(stampFile, lockHash);
	const stale = existsSync(vite) && readFileSync(stampFile, 'utf8').trim() !== lockHash;
	let installed = false;
	if (!existsSync(vite) || stale) {
		say(stale ? 'package-lock.json changed - reinstalling dependencies...' : 'installing dependencies...');
		if (npm('ci', '--no-audit', '--no-fund') !== 0) fail('npm ci failed. Check: node -v && npm -v');
		if (!existsSync(vite)) fail('local vite missing after npm ci - Node/npm install is broken.');
		writeFileSync(stampFile, lockHash);
		installed = true;
	}

	let why = '';
	if (force) why = 'forced';
	else if (installed) why = 'dependencies reinstalled';
	else if (!existsSync('build/index.html') || !existsSync('build/version.json')) why = 'build/ is missing';
	else if (srcNewerThan(mtime('build/index.html'))) why = 'src is newer than build/';
	if (!why) return;

	say(`building frontend (${why})...`);
	if (npm('run', 'build') !== 0) fail('build failed. Try: delete node_modules & .svelte-kit, then run again.');
	if (!existsSync('build/index.html')) fail('build/index.html was not created - broken build.');
}

function readDomain() {
	// M1ID_DOMAIN з .env (як у батнику), інакше з оточення, інакше m1id.xyz
	let domain = process.env.M1ID_DOMAIN || 'm1id.xyz';
	if (existsSync('.env')) {
		for (const line of readFileSync('.env', 'utf8').split(/\r?\n/)) {
			const i = line.indexOf('=');
			if (i > 0 && !line.trimStart().startsWith('#') && line.slice(0, i).trim().toUpperCase() === 'M1ID_DOMAIN')
				domain = line.slice(i + 1).trim();
		}
	}
	if (!/^[A-Za-z0-9][A-Za-z0-9.-]*$/.test(domain))
		fail('M1ID_DOMAIN in .env is invalid: allowed are letters, digits, "." and "-" only');
	return domain;
}

prepare();
if (mode === 'start') {
	const domain = readDomain();
	console.log('');
	say(`frontend serving on http://0.0.0.0:${process.env.M1ID_FRONT_PORT || 4173}`);
	say(`domain      : https://${domain}  (+ https://m.${domain})`);
	say(`api         : https://mapi.${domain}  (Caddy -> :4174)`);
	say('press Ctrl+C to stop');
	const child = spawn(process.execPath, [join('scripts', 'serve.mjs')], {
		stdio: 'inherit',
		env: { ...process.env, M1ID_DOMAIN: domain }
	});
	// Ctrl+C отримує і сам сервер — лише чекаємо на його вихід
	process.on('SIGINT', () => {});
	child.on('exit', (code, signal) => {
		say(`frontend stopped (${signal ?? `exit code ${code}`}).`);
		process.exit(code ?? 1);
	});
}
