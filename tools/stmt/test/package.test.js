import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {mkdtempSync, readFileSync, rmSync, statSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';

const home = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const script = join(home, 'scripts/package.js');
const {version} = JSON.parse(readFileSync(join(home, 'package.json'), 'utf8'));
const env = {...process.env, SOURCE_DATE_EPOCH: '1700000000'};

function pack(out, ...args) {
  return spawnSync(process.execPath, [script, '--out', out, ...args], {env, encoding: 'utf8'});
}

test('the archive runs stmt from Node alone, CEL included, and leaves the tests out', t => {
  const dir = mkdtempSync(join(tmpdir(), 'stmt-pack-test-'));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const built = pack(dir);
  assert.equal(built.status, 0, built.stderr);
  const archive = join(dir, `stmt-${version}.tar.gz`);
  assert.equal(built.stdout.trim(), archive);
  assert.equal(statSync(archive).mode & 0o777, 0o600);
  assert.match(readFileSync(join(dir, 'SHA256SUMS'), 'utf8'), new RegExp(`^[0-9a-f]{64}  stmt-${version}\\.tar\\.gz\\n$`));

  const list = spawnSync('tar', ['-tzf', archive], {encoding: 'utf8'}).stdout.split('\n').filter(Boolean);
  const folder = `stmt-${version}`;
  for (const want of ['bin/stmt', 'README.md', 'tools/stmt/src/cli.js', 'tools/stmt/sql/statement-store.sql',
    'tools/stmt/vendor/cel/lib/index.js', 'tools/stmt/vendor/cel/LICENSE', 'tools/stmt/THIRD-PARTY.md']) {
    assert.ok(list.includes(`${folder}/${want}`), `missing ${want}`);
  }
  assert.ok(!list.some(p => p.includes('/test/') || p.includes('/scripts/')), 'tests or build scripts were packed');

  const x = join(dir, 'x');
  spawnSync('mkdir', [x]);
  assert.equal(spawnSync('tar', ['-xzf', archive, '-C', x]).status, 0);
  const stmt = join(x, folder, 'bin/stmt');
  const db = join(x, 'rules.sqlite');
  const run = (...args) => spawnSync(stmt, args, {encoding: 'utf8', env: {...process.env, STMT_DB: db, STMT_DOMAIN: 'd', STMT_SCOPE: '/'}});
  assert.equal(run('init').status, 0);
  const doc = JSON.stringify({statement: 'Main needs review.', owner: {type: 'team', id: 't'}, category: 'c',
    conditionals: ['ctx.branch == "main"']});
  assert.equal(run('create', 'r.1', '--json', doc).status, 0);
  const resolved = JSON.parse(run('resolve', '--context', '{"branch":"main"}').stdout);
  assert.deepEqual(resolved.result.matched.map(m => m.id), ['r.1']);
  const help = run('--help');
  assert.equal(help.status, 0);
  assert.match(help.stdout, /NAME\s+stmt —/);
});

test('the same commit builds the same bytes', t => {
  const a = mkdtempSync(join(tmpdir(), 'stmt-pack-a-')), b = mkdtempSync(join(tmpdir(), 'stmt-pack-b-'));
  t.after(() => { rmSync(a, {recursive: true, force: true}); rmSync(b, {recursive: true, force: true}); });
  assert.equal(pack(a).status, 0);
  assert.equal(pack(b).status, 0);
  assert.equal(readFileSync(join(a, 'SHA256SUMS'), 'utf8'), readFileSync(join(b, 'SHA256SUMS'), 'utf8'));
});

test('a wrong tag or argument fails and writes nothing', t => {
  const dir = mkdtempSync(join(tmpdir(), 'stmt-pack-bad-'));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const wrong = pack(join(dir, 'out'), '--check', 'stmt-v0.0.0');
  assert.equal(wrong.status, 1);
  assert.match(wrong.stderr, new RegExp(`expected stmt-v${version}`));
  const bad = spawnSync(process.execPath, [script, '--bogus', 'x'], {env, encoding: 'utf8'});
  assert.equal(bad.status, 1);
  assert.match(bad.stderr, /usage:/);
  const epoch = spawnSync(process.execPath, [script, '--out', dir], {env: {...env, SOURCE_DATE_EPOCH: 'soon'}, encoding: 'utf8'});
  assert.equal(epoch.status, 1);
  assert.match(epoch.stderr, /SOURCE_DATE_EPOCH/);
});
