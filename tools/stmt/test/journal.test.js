import test from 'node:test';
import assert from 'node:assert/strict';
import { fixture, action } from './helpers.js';
import { deliver, inspect, journal } from '../src/events.js';
import { claim, acknowledge } from '../src/work.js';
import { run } from '../src/command.js';
import { get } from '../src/store.js';

test('scope-local journal pages and pending recovery survive repeated event delivery and worker completion', t => {
  const f = fixture(t),
    a = f.scope('/a'),
    b = f.scope('/b');
  f.add('checks', { rule: action() });
  const send = (s, id) => deliver(s, 'AFTER', { id, operation: 'code.write' });
  for (const key of ['one', 'two', 'three']) send(a, key);
  send(b, 'one');
  send(b, 'two');
  send(a, 'one');
  let page = journal(a, { limit: 2 });
  assert.deepEqual(page.events.map(r => r.sequence), [1, 2]);
  assert.equal(page.has_more, true);
  page = journal(a, { after: page.cursor, limit: 2 });
  assert.equal(page.events[0].id, 'three');
  assert.equal(page.has_more, false);
  assert.deepEqual(journal(a, { after: 3 }), { events: [], cursor: 3, has_more: false });
  assert.equal(inspect(b, 'one').sequence, 1);
  const job = claim(a, { event_id: 'one', worker: 'w' }).item;
  acknowledge(a, { action_id: job.action_id, token: job.token, status: 'succeeded' });
  const env = { STMT_DB: f.path, STMT_DOMAIN: f.domain, STMT_SCOPE: '/a' };
  const recovered = run(['events', '--json', '{"pending_only":true}'], env).body.result;
  assert.deepEqual(recovered.events.map(x => x.id), ['two', 'three']);
  assert.equal(journal(b, { pending_only: true }).events.length, 2);
  assert.throws(() => journal(a, { pending_only: 1 }), /Boolean/);
  assert.throws(() => journal(a, { limit: 201 }), /range/);
});
test('legacy direct writes remain visible and SQLite protects scope, revision options and event history', t => {
  const f = fixture(t),
    s = f.root,
    db = s.db;
  db.exec(
    "INSERT INTO statement_snapshots(statement_id,revision,statement,owner_id,owner_type,category) VALUES('plain',1,'From v2','id','team','q')"
    );
  assert.equal(get(s, 'plain').scope, '/');
  f.add('new', { rule: action() });
  deliver(s, 'AFTER', { id: 'x', operation: 'code.write' });
  for (const command of [
      "UPDATE events SET root='z'", "DELETE FROM events", "INSERT OR REPLACE INTO events SELECT * FROM events",
      "UPDATE locations SET scope='/s'", "DELETE FROM locations", "UPDATE revision_options SET enabled=0",
      "DELETE FROM revision_options", "INSERT OR REPLACE INTO revision_options SELECT * FROM revision_options"
    ]) assert.throws(() => db.exec(command));
  db.prepare("INSERT OR REPLACE INTO locations VALUES('new','/s')").run();
  assert.equal(get(s, 'new').scope, '/');
});
