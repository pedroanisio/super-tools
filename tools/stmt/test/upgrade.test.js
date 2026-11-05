import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { fixture } from './helpers.js';
import { openStore, get } from '../src/store.js';
import { run } from '../src/command.js';

test(
  'v1 migrations preserve long historical Unicode, fail an oversized current revision and bind an approved legacy domain',
  t => {
    const f = fixture(t),
      path = join(f.dir, 'v1.sqlite');
    let raw = new DatabaseSync(path);
    raw.exec(readFileSync(new URL('./fixtures/v1.sql', import.meta.url), 'utf8'));
    const key = 'Política original',
      long = '🚀'.repeat(513);
    const insert = `INSERT INTO statement_revisions(statement_id,revision,statement,owner_type,owner_id,category)
    VALUES(?,? ,?,'team','old','testing')`;
    raw.prepare(insert).run(key, 1, long);
    raw.close();
    assert.throws(() => openStore(path, 'migrated', '/', true, true), /compliant/);
    raw = new DatabaseSync(path);
    assert.equal(raw.prepare('pragma user_version').get().user_version, 0);
    raw.prepare(insert).run(key, 2, '🚀'.repeat(512));
    raw.close();
    const s = openStore(path, 'migrated', '/', true, true);
    assert.equal(get(s, key, 1).statement, long);
    assert.equal(get(s, key).revision, 2);
    assert.equal(s.db.prepare('pragma foreign_key_check').all().length, 0);
    s.db.close();
    if (process.platform !== 'win32') assert.equal(statSync(f.path).mode & 0o777, 0o600);
  });
test('an invalid legacy CEL head fails adoption atomically and can be superseded without rewriting history', t => {
  const f = fixture(t),
    path = join(f.dir, 'v2.sqlite');
  let raw = new DatabaseSync(path);
  raw.exec(readFileSync(new URL('../sql/statement-store.sql', import.meta.url), 'utf8'));
  const insert = `INSERT INTO statement_revisions(statement_id,revision,statement,owner_type,owner_id,category,conditionals)
    VALUES('m',?,'Legacy','team','a','q',?)`;
  raw.prepare(insert).run(1, '["undeclared == 1"]');
  raw.close();
  const env = { STMT_DB: path, STMT_DOMAIN: 'migrated', STMT_SCOPE: '/' };
  const rejected = run(['init', '--adopt'], env);
  assert.equal(rejected.body.error.code, 'LEGACY_INVALID');
  assert.match(rejected.body.error.message, /head m/);
  raw = new DatabaseSync(path);
  assert.equal(raw.prepare("SELECT count(*) AS n FROM sqlite_schema WHERE name='engine_meta'").get().n, 0);
  raw.prepare(insert).run(2, '[]');
  raw.close();
  assert.equal(run(['init', '--adopt'], env).exit, 0);
  assert.equal(run(['history', 'm'], env).body.result.length, 2);
});
