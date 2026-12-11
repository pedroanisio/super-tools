import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { fixture, doc, item, rejects } from './helpers.js';
import { openStore, active, save, get, exportScope } from '../src/store.js';
import { document } from '../src/model.js';
import { run } from '../src/command.js';
import { convertMarkdown } from '../src/markdown.js';

const sql = name => readFileSync(new URL(name, import.meta.url), 'utf8');

test('tags are validated, canonicalized and part of a revision', t => {
  const { root } = fixture(t);
  assert.deepEqual(document(doc({ tags: ['review', 'ci', 'a.b:c-d_e'] })).tags, ['a.b:c-d_e', 'ci', 'review']);
  assert.deepEqual(document(doc()).tags, []);
  const bad = [{ tags: 'ci' }, { tags: ['ci', 'ci'] }, { tags: ['CI'] }, { tags: [''] }, { tags: ['-x'] },
    { tags: ['a b'] }, { tags: [7] }, { tags: [null] }, { tags: ['x'.repeat(65)] },
    { tags: Array.from({ length: 33 }, (_, i) => 't' + i) }
  ];
  for (const b of bad) assert.throws(() => document(doc(b)), /tag/, JSON.stringify(b));
  assert.equal(document(doc({ tags: Array.from({ length: 32 }, (_, i) => 't' + i) })).tags.length, 32);

  save(root, [item('r', doc({ tags: ['review', 'ci'] }))]);
  assert.deepEqual(get(root, 'r').tags, ['ci', 'review']);
  // A tags-only edit is a real change, not an idempotent no-op.
  assert.equal(save(root, [item('r', doc({ tags: ['ci', 'review'] }), 1)], true)[0].changed, false);
  assert.equal(save(root, [item('r', doc({ tags: ['ci'] }), 1)], true)[0].changed, true);
  assert.deepEqual(get(root, 'r', 1).tags, ['ci', 'review']);
  assert.deepEqual(get(root, 'r').tags, ['ci']);
  assert.deepEqual(exportScope(root).statements[0].document.tags, ['ci']);
  rejects(() => root.db.prepare("UPDATE revision_options SET tags='[]'").run(), /immutable/);
  root.db.prepare(`INSERT INTO statement_snapshots(statement_id,revision,statement,owner_type,owner_id,category)
    VALUES('raw',1,'x','t','o','c')`).run();
  rejects(() => root.db.prepare("INSERT INTO revision_options VALUES('raw',1,1,'[]',NULL,'{}')").run(), /CHECK/);
});

test('an engine v1 database upgrades in place: old revisions read no tags, new revisions carry them', t => {
  const f = fixture(t),
    path = join(f.dir, 'engine-v1.sqlite');
  const raw = new DatabaseSync(path);
  raw.exec(sql('../sql/statement-store.sql'));
  raw.exec(sql('./fixtures/engine-v1.sql'));
  raw.prepare("INSERT INTO engine_meta VALUES(1,'acme',1)").run();
  raw.prepare(`INSERT INTO statement_snapshots(statement_id,revision,statement,owner_type,owner_id,category)
    VALUES('old',1,'Old rule.','team','ops','quality')`).run();
  raw.prepare("INSERT INTO revision_options VALUES('old',1,1,'[]',NULL)").run();
  raw.close();

  const s = openStore(path, 'acme', '/');
  t.after(() => s.db.close());
  assert.equal(s.db.prepare('SELECT version FROM engine_meta').get().version, 2);
  assert.deepEqual(get(s, 'old').tags, []);
  assert.equal(s.db.prepare('pragma foreign_key_check').all().length, 0);
  save(s, [item('old', doc({ tags: ['legacy'] }), 1)]);
  assert.deepEqual(get(s, 'old', undefined, true).map(r => r.tags), [[], ['legacy']]);
  // Reopening an upgraded file is a no-op.
  openStore(path, 'acme', '/').db.close();
  assert.equal(get(s, 'old').revision, 2);
});

test('fresh databases start at engine schema 2', t => {
  const f = fixture(t);
  assert.equal(f.root.db.prepare('SELECT version FROM engine_meta').get().version, 2);
  const env = { STMT_DB: join(f.dir, 'new.db'), STMT_DOMAIN: 'acme', STMT_SCOPE: '/' };
  assert.equal(run(['init'], env).body.result.engine_schema, 2);
});

test('list filters by every requested tag and by category', t => {
  const f = fixture(t),
    env = { STMT_DB: f.path, STMT_DOMAIN: 'acme', STMT_SCOPE: '/' };
  f.add('both', { tags: ['ci', 'review'] });
  f.add('ci', { tags: ['ci'], category: 'build' });
  f.add('none', {});
  const ids = (...args) => run(['list', ...args], env).body.result.map(r => r.id);
  assert.deepEqual(ids('--tag', 'ci'), ['both', 'ci']);
  assert.deepEqual(ids('--tag', 'ci', '--tag', 'review'), ['both']);
  assert.deepEqual(ids('--tag', 'ci', '--category', 'build'), ['ci']);
  assert.deepEqual(ids('--tag', 'absent'), []);
  assert.equal(run(['list', '--tag', 'Bad Tag'], env).exit, 2);
  assert.deepEqual(active(f.root).find(r => r.id === 'both').tags, ['ci', 'review']);
});

test('convert-md applies optional tags to every converted paragraph', () => {
  const opts = { source: 'A.md', prefix: 'a', owner: { type: 'team', id: 'x' }, category: 'g' };
  const out = convertMarkdown('One.\n\nTwo.\n', { ...opts, tags: ['migrated', 'agents'] });
  assert.deepEqual(out.statements.map(s => s.document.tags), [['agents', 'migrated'], ['agents', 'migrated']]);
  assert.deepEqual(convertMarkdown('One.\n', opts).statements[0].document.tags, []);
  assert.throws(() => convertMarkdown('One.\n', { ...opts, tags: ['Nope!'] }), /tag/);
});
