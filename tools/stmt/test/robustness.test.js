import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fixture, doc, action } from './helpers.js';
import { run } from '../src/command.js';
import { now } from '../src/common.js';
import { tick, journal } from '../src/events.js';
import { calendar } from '../src/schedule.js';

test('Markdown evidence hashes original bytes including BOM and CRLF', t => {
  const f = fixture(t),
    file = join(f.dir, 'SKILL.md');
  const text = '\uFEFF# Scope\r\n\r\nUse reviews.\r\n';
  writeFileSync(file, text);
  const metadata = { prefix: 'skill', owner: { type: 'team', id: 'author' }, category: 'guide' };
  const converted = run(['convert-md', '--markdown', file, '--json', JSON.stringify(metadata)]).body.result;
  assert.equal(converted.sha256, createHash('sha256').update(Buffer.from(text)).digest('hex'));
  assert.equal(converted.statements[0].document.statement, '# Scope');
});
test('an overlapping process that times out on the writer lock returns a retryable result and writes no revision',
t => {
  const f = fixture(t),
    db = f.root.db,
    env = { STMT_DB: f.path, STMT_SCOPE: '/', STMT_DOMAIN: 'acme' };
  db.exec('BEGIN IMMEDIATE');
  const args = ['create', 'locked', '--json', JSON.stringify(doc())];
  try {
    const result = run(args, env);
    assert.equal(result.exit, 5);
    assert.equal(result.body.error.code, 'BUSY');
    assert.equal(db.prepare('SELECT count(*) AS n FROM statement_revisions').get().n, 0);
  } finally { db.exec('ROLLBACK'); }
  assert.equal(run(args, env).exit, 0);
});
test('oversized scheduler batches roll back and CEL errors produce pinned indeterminate slots', t => {
  const f = fixture(t),
    s = f.root,
    at = now();
  const tr = { kind: 'SCHEDULE', mode: 'EVERY', cron: '* * * * *', timezone: 'UTC' };
  s.db.prepare(`INSERT INTO statement_snapshots(statement_id,revision,statement,owner_type,owner_id,
    category,revised_at,conditionals,rule) VALUES('minute',1,'Check','team','q','q',?,?,?)`)
    .run(at - 90000, '["ctx.ready == true"]', JSON.stringify(action('a.b', tr)));
  assert.throws(() => tick(s, { from: at - 86400, until: at }), /1000/);
  assert.equal(journal(s, {}).events.length, 0);
  const env = { STMT_DB: f.path, STMT_SCOPE: '/', STMT_DOMAIN: 'acme' };
  const response = run(['tick', '--json', JSON.stringify({ from: at - 60, until: at })], env);
  assert.equal(response.exit, 4);
  assert.equal(response.body.result.events[0].decision, 'INDETERMINATE');
  assert.throws(() => calendar('* * * * *', '+01:00'), /IANA/);
});
