import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fixture, doc, item, action, gateRule, rejects, trigger } from './helpers.js';
import { openStore, active, heads, save, get, exportScope } from '../src/store.js';
import { document } from '../src/model.js';
import { resolve } from '../src/events.js';
import { now } from '../src/common.js';

test('CAS, full snapshots, Unicode, expired/disabled heads and immutable history', t => {
  const { root } = fixture(t), key = 'review';
  const data = doc({ statement: '🦉'.repeat(512), evidence: [{ ref: 'README', locator: 'p2', sha256: 'sample' }],
    ttl_seconds: 3 });
  assert.deepEqual(save(root, [item(key, data)]), [{ id: key, revision: 1, changed: true }]);
  assert.equal(get(root, key).evidence[0].locator, 'p2');
  assert.equal(active(root, get(root, key).expires_at).length, 0);
  assert.equal(active(root, get(root, key).expires_at - 1).length, 1);
  rejects(() => save(root, [item(key, data)]), /conflict/);
  assert.equal(save(root, [item(key, data)], true)[0].changed, false);
  save(root, [item(key, doc({ enabled: false }), 1)]);
  assert.deepEqual(active(root), []);
  assert.equal(get(root, key, 1).statement, data.statement);
  assert.equal(get(root, key, undefined, true).length, 2);
  assert.equal(exportScope(root).statements[0].document.enabled, false);
  rejects(() => get(root, 'missing'), /unavailable/);
  for (const statement of ['', 'a\0b', 'Ó'.repeat(513), 'e\u0301'.repeat(257), ' \t ']) {
    rejects(() => save(root, [item('bad', doc({ statement }))]), /statement/);
  }
  assert.equal(document(doc({ statement: 'e\u0301'.repeat(256) })).statement.length, 512);
});
test('domain identity, registered segment paths, inheritance and immutable ownership', t => {
  const f = fixture(t),
    a = f.scope('/api'),
    b = f.scope('/api2'),
    deep = f.scope('/api/pay');
  for (const [key, s] of [
      ['global', f.root],
      ['local', a],
      ['leaf', deep],
      ['sibling', b]
    ]) f.add(key, {}, s);
  assert.deepEqual(active(deep).map(r => r.id), ['leaf', 'local', 'global']);
  assert.deepEqual(exportScope(deep).statements.map(r => r.id), ['leaf']);
  rejects(() => get(a, 'leaf'), /unavailable/);
  rejects(() => get(deep, 'sibling'), /unavailable/);
  rejects(() => save(deep, [item('global', doc(), 1)]), /unavailable/);
  rejects(() => openStore(f.path, 'other', '/'), /unavailable/);
  rejects(() => openStore(f.path, 'acme', '/typo'), /unavailable/);
  rejects(() => openStore(f.path, 'acme', '/no/parent', false, false, true), /unavailable/);
  rejects(() => openStore(f.path, 'acme', '/api', true), /root/);
  rejects(() => openStore(join(f.dir, 'absent'), 'acme', '/'), /unavailable/);
  assert.equal(heads(deep, true).length, 4);
  for (const p of ['relative', '/api/', '/api/../api2', '//', '/a//b']) rejects(() => openStore(f.path, 'acme', p),
    /scope/);
});
test('effective guidance explains override priority, specificity and lexical ties', t => {
  const f = fixture(t),
    s = f.scope('/api');
  f.add('b', { override_key: 'style' });
  f.add('z', { override_key: 'style' }, s);
  f.add('a', { override_key: 'style' }, s);
  f.add('always', {});
  f.add('n/a'.replace('/', '.'), { conditionals: ["ctx.enabled == true"] });
  let r = resolve(s, { context: { enabled: false } });
  assert.deepEqual(r.matched.map(x => x.id), ['a', 'always']);
  assert.deepEqual(r.shadowed.map(x => [x.id, x.shadowed_by]), [
    ['z', 'a'],
    ['b', 'a']
  ]);
  save(f.root, [item('b', doc({ override_key: 'style', priority: 0 }), 1)]);
  r = resolve(s, {});
  assert.equal(r.matched[0].id, 'b');
  assert.equal(r.errors.length, 1);
});
test('transactional forward references, invalid graph edits and rollback', t => {
  const f = fixture(t),
    root = f.root,
    child = f.scope('/child');
  const make = (id, requires = [], opts = {}) => item(id, doc({ rule: action(), requires, ...opts }));
  save(root, [make('child', ['parent']), make('parent')]);
  rejects(() => save(root, [{ ...make('parent', ['child']), expected_revision: 1 }]), /Cyclic/);
  assert.equal(get(root, 'parent').revision, 1);
  rejects(() => save(root, [item('parent', doc(), 1)]), /Prerequisite/);
  rejects(() => save(root, [make('new', ['parent'], { rule: action('code.check', trigger('BEFORE')) })]),
    /Prerequisite/);
  rejects(() => save(root, [make('new', ['unknown']), make('extra')]), /Prerequisite/);
  rejects(() => get(root, 'extra'), /unavailable/);
  save(child, [make('private'), make('cross', ['parent'])]);
  rejects(() => save(root, [make('invalid', ['private'])]), /visible/);
  rejects(() => save(root, []), /1..1000/);
  rejects(() => save(root, [make('q'), make('q')]), /Duplicate/);
  rejects(() => save(root, [item('missing', doc(), 5)]), /conflict/);
});
test('malformed authoring fields and incompatible rule shapes fail at write', () => {
  const invalid = [{ alien: 1 }, { owner: null }, { owner: { type: 'a' } }, { category: '' }, { priority: 5 },
    { ttl_seconds: 0 },
    { enabled: 0 }, { evidence: {} }, { evidence: [{}] }, { evidence: [{ ref: 'd', locator: 3 }] },
    { conditionals: 'true' },
    { conditionals: ['1+2'] }, { conditionals: ['undefined_var'] }, { conditionals: ['['] },
    { requires: ['x'] }, { requires: ['x', 'x'] }, { requires: [null] }, { rule: [] },
  { rule: { effect: 'MAY' } },
    { rule: { ...gateRule(), action: { operation: 'code.check' } } }, { rule: { effect: 'BLOCK',
      trigger: trigger() } },
    { rule: action('bad') }, { rule: action('a.b', { kind: 'TICK' }) }, { rule: action('a.b', { ...trigger(),
        phase: 'ON' }) },
    { rule: action('a.b', { kind: 'SCHEDULE', mode: 'OTHER' }) }, { rule: action('a.b', { kind: 'SCHEDULE',
        mode: 'AT', at: -1 }) },
    { rule: action('a.b', { kind: 'SCHEDULE', mode: 'EVERY', interval_seconds: 0, anchor_at: 0 }) },
    { rule: action('a.b', { kind: 'SCHEDULE', mode: 'EVERY', cron: '* *', timezone: 'UTC' }) },
    { override_key: 'bad key' }, { override_key: 'abc', rule: action() }
  ];
  for (const bad of invalid) assert.throws(() => document(doc(bad)));
});
test('legacy SQLite adoption is explicit and retains timestamps, data, evidence and root ownership', t => {
  const f = fixture(t),
    file = join(f.dir, 'old.db');
  let db = new DatabaseSync(file);
  db.exec(readFileSync(new URL('../sql/statement-store.sql', import.meta.url), 'utf8'));
  db.prepare(
      "INSERT INTO statement_snapshots(statement_id,revision,statement,owner_type,owner_id,category,evidence) VALUES('old',1,'Legacy','team','qa','test',?)"
      )
    .run('[{"ref":"manual"}]');
  db.close();
  rejects(() => openStore(file, 'legacy', '/'), /Initialize/);
  rejects(() => openStore(file, 'legacy', '/', true), /adopt/);
  const s = openStore(file, 'legacy', '/', true, true);
  assert.equal(get(s, 'old').scope, '/');
  assert.equal(get(s, 'old').evidence[0].ref, 'manual');
  save(s, [item('old', doc(), 1)]);
  assert.equal(get(s, 'old', 1).statement, 'Legacy');
  s.db.close();
  const foreign = join(f.dir, 'else.db');
  db = new DatabaseSync(foreign);
  db.exec('create table unrelated(x)');
  db.close();
  rejects(() => openStore(foreign, 'own', '/', true), /Unrecognized/);
  f.root.db.exec('UPDATE engine_meta SET version=9');
  rejects(() => openStore(f.path, 'acme', '/'), /Unsupported/);
  assert.ok(now() > 0);
});
