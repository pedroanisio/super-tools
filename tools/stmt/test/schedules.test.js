import test from 'node:test';
import assert from 'node:assert/strict';
import { fixture, doc, item, action, rejects } from './helpers.js';
import { calendar, slots } from '../src/schedule.js';
import { save, get } from '../src/store.js';
import { now } from '../src/common.js';
import { tick, inspect } from '../src/events.js';
const epoch = s => Date.parse(s) / 1000;
test('AT, interval anchor, open interval and schedule-window bounds', () => {
  assert.deepEqual(slots({ mode: 'AT', at: 10 }, 9, 10, 5), [10]);
  assert.deepEqual(slots({ mode: 'AT', at: 10 }, 10, 20, 0), []);
  assert.deepEqual(slots({ mode: 'EVERY', interval_seconds: 4, anchor_at: 2 }, 3, 14, 7), [10, 14]);
  assert.deepEqual(slots({ mode: 'EVERY', interval_seconds: 4, anchor_at: 20 }, 0, 18, 1), []);
  rejects(() => slots({ mode: 'EVERY', interval_seconds: 1, anchor_at: 0 }, 0, 1001, 0), /1000/);
});
test('calendar wall time, weekday OR semantics, ranges/lists/names, DST gap and fold', () => {
  const monday = epoch('2026-11-02T12:00:00Z'),
    sat = epoch('2026-11-07T12:00:00Z');
  const week = calendar('0 9 * * MON-FRI', 'America/Sao_Paulo');
  assert.equal(week(monday), true);
  assert.equal(week(sat), false);
  assert.strictEqual(week, calendar('0 9 * * MON-FRI', 'America/Sao_Paulo'));
  assert.equal(calendar('0 9 7 NOV MON', 'America/Sao_Paulo')(sat), true);
  assert.equal(calendar('0,10-20/5 9 * 11 1-5', 'America/Sao_Paulo')(monday + 15 * 60), true);
  assert.equal(calendar('0/15 * * * 7', 'UTC')(epoch('2026-11-08T13:30:00Z')), true);
  const spring = calendar('30 2 * * *', 'America/New_York');
  assert.equal(spring(epoch('2026-03-08T07:30:00Z')), false);
  const tr = { mode: 'EVERY', cron: '30 1 * * *', timezone: 'America/New_York' };
  const a = epoch('2026-11-01T05:30:00Z'),
    b = a + 3600;
  assert.deepEqual(slots(tr, a - 60, b, 0), [a, b]);
  for (const x of ['* *', '* * * * xxx', '60 * * * *', '*/0 * * * *', '1--2 * * * *',
      '5-1 * * * *', '* * * * 8', '2/2/2 * * * *', 'x * * * *'
    ]) rejects(() => calendar(x, 'UTC'), /cron|range/);
  rejects(() => calendar('* * * * *', 'Invalid/Zone'), /time zone/);
});
test('tick persists one plan per UTC slot, pins overlapping windows, and rejects changed context', t => {
  const f = fixture(t),
    s = f.root,
    at = now();
  // Import a v2 record at a fixed earlier timestamp to exercise due windows without sleeps.
  const addAt = (id, tr, when, ttl = null) => {
    s.db.prepare('INSERT INTO locations VALUES(?,?)').run(id, '/');
    s.db.prepare(`INSERT INTO statement_snapshots(statement_id,revision,statement,owner_type,owner_id,category,revised_at,ttl_seconds,rule)
      VALUES(?,1,'Scheduled check','team','q','ops',?,?,?)`).run(id, when, ttl, JSON.stringify(action('code.check',
      tr)));
  };
  addAt('once', { kind: 'SCHEDULE', mode: 'AT', at: at - 1 }, at - 120, 3600);
  addAt('interval', { kind: 'SCHEDULE', mode: 'EVERY', interval_seconds: 60, anchor_at: at - 121 }, at - 120);
  addAt('expired', { kind: 'SCHEDULE', mode: 'AT', at: at - 1 }, at - 120, 1);
  const args = { from: at - 90, until: at, context: { q: 1 } };
  let r = tick(s, args);
  assert.deepEqual(r.events.map(x => x.actions.length), [1, 2]);
  assert.ok(r.events.every(x => !x.replayed));
  assert.ok(tick(s, args).events.every(x => x.replayed));
  assert.equal(inspect(s, 'schedule:' + (at - 1)).input.slot, at - 1);
  save(s, [item('once', doc({ enabled: false }), 1), item('interval', doc({ enabled: false }), 1)]);
  assert.ok(tick(s, args).events.every(x => x.replayed));
  rejects(() => tick(s, { ...args, context: { q: 2 } }), /payload/);
  rejects(() => tick(s, { from: at - 90000, until: at }), /24 hours/);
  rejects(() => tick(s, { from: at, until: at + 100 }), /integer/);
  assert.equal(get(s, 'expired').ttl_seconds, 1);
});
