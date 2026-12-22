/**
 * Збірка фронту + мобільні кадри для лендінгу (static/landing-shots/m-*.jpg).
 * Заміна make_mobile_shots.bat:  node scripts/mobile-shots.mjs
 * Увесь вивід — у shots_log.txt (поруч із package.json).
 * Увага: як і батник, збирає в build/ — тобто в теку, яку віддає живий serve.mjs.
 */
import { spawnSync } from 'node:child_process';
import { appendFileSync, closeSync, openSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const LOG = join(ROOT, 'shots_log.txt');
const NPM = join(dirname(process.execPath), 'node_modules', 'npm', 'bin', 'npm-cli.js');

// дочірній процес пише stdout+stderr у лог (flags: 'w' — новий лог, 'a' — дописати)
function runLogged(argv, flags) {
	const fd = openSync(LOG, flags);
	try {
		const r = spawnSync(process.execPath, argv, { cwd: ROOT, stdio: ['ignore', fd, fd] });
		return r.status ?? 1;
	} finally {
		closeSync(fd);
	}
}

console.log('[1/2] npm run build ...');
if (runLogged([NPM, 'run', 'build'], 'w') !== 0) {
	appendFileSync(LOG, 'BUILD FAILED\r\n');
	console.log('Збірка впала - див. shots_log.txt');
	process.exit(1);
}
console.log('[2/2] node tools/shots.mjs --mobile ...');
const code = runLogged([join('tools', 'shots.mjs'), '--mobile'], 'a');
appendFileSync(LOG, `DONE exit=${code}\r\n`);
console.log('Готово - див. shots_log.txt');
process.exit(code);
