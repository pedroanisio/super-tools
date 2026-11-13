import test from 'node:test';
import assert from 'node:assert/strict';
import { fixture, doc, item, action, gateRule, trigger, rejects } from './helpers.js';
import { deliver, inspect } from '../src/events.js';
import { work, claim, acknowledge } from '../src/work.js';
import { save } from '../src/store.js';
import { bindings, matches, compile } from '../src/cel.js';

const send = (s, id, extra = {}) => deliver(s, 'AFTER', { id, operation: 'code.write', ...extra });
const before = (s, id, extra = {}) => deliver(s, 'BEFORE', { id, operation: 'code.write', ...extra });
test('inherited deny wins over higher-priority local actions, and errors close the gate', t => {
  const f = fixture(t),
    child = f.scope('/repo');
  f.add('mandatory', { priority: 4, rule: gateRule(), conditionals: ["ctx.branch == 'main' && !ctx.reviewed"] });
  f.add('before.action', { priority: 0, rule: action('audit.log', trigger('BEFORE')) }, child);
  let d = before(child, 'a', { context: { branch: 'main', reviewed: false } });
  assert.equal(d.decision, 'BLOCK');
  assert.deepEqual(d.actions, []);
  assert.deepEqual(work(child, 'a'), []);
  d = before(child, 'b', { context: { branch: 'main' } });
  assert.equal(d.decision, 'INDETERMINATE');
  assert.equal(d.errors[0].id, 'mandatory');
  assert.equal(work(child, 'b').length, 0);
  d = before(child, 'c', { context: { branch: 'main', reviewed: true } });
  assert.equal(d.decision, 'ALLOW');
  assert.equal(d.actions.length, 1);
  assert.equal(before(child, 'd', { context: { branch: 'feature' } }).decision, 'ALLOW');
  f.add('another', { rule: gateRule(), conditionals: ['ctx.missing == 1'] });
  d = before(child, 'e', { context: { branch: 'main', reviewed: false } });
  assert.equal(d.decision, 'BLOCK');
  assert.ok(d.errors.length);
  rejects(() => send(child, 'bad', { cause: 'a' }), /did not permit/);
  rejects(() => send(f.root, 'outside', { cause: 'c' }), /unavailable/);
  rejects(() => inspect(f.root, 'a'), /unavailable/);
});
test('canonical retries return the original plan even after revisions; reused payload and causal loops are rejected',
  t => {
    const f = fixture(t),
      s = f.root;
    f.add('a', { rule: action(), conditionals: ["event.phase == 'AFTER' && scope == '/' && domain == 'acme'"] });
    const first = send(s, 'e1', { context: { a: 1, b: 2 } });
    assert.equal(first.actions.length, 1);
    save(s, [item('a', doc({ enabled: false }), 1)]);
    const replay = send(s, 'e1', { context: { b: 2, a: 1 } });
    assert.equal(replay.replayed, true);
    assert.deepEqual(replay.actions, first.actions);
    assert.equal(inspect(s, 'e1').actions[0].revision, 1);
    rejects(() => send(s, 'e1', { context: { a: 3 } }), /different payload/);
    assert.deepEqual(send(s, 'e2').actions, []);
    const g = before(s, 'g');
    const a = send(s, 'g.after', { cause: 'g' });
    assert.equal(g.depth, 0);
    assert.equal(a.root, 'g');
    assert.equal(a.depth, 1);
    rejects(() => before(s, 'loop', { cause: 'g.after' }), /cycle/);
    rejects(() => send(s, 'schedule:100'), /Reserved/);
    rejects(() => send(s, 'x', { context: 'forged' }), /object/);
    let parent = 'g';
    for (let n = 1; n <= 16; n++) { const e = deliver(s, 'AFTER', { id: 'p' + n, operation: 'op.x' + n,
        cause: parent });
      parent = e.event_id; }
    rejects(() => deliver(s, 'AFTER', { id: 'overflow', operation: 'step.new', cause: parent }), /depth/);
  });
test('ordered DAG with a join waits for both parents and respects precedence among available tasks', t => {
  const f = fixture(t),
    s = f.root;
  save(s, [item('join', doc({ priority: 0, requires: ['a', 'b'], rule: action('report.send') })),
    item('a', doc({ priority: 4, rule: action('a.run') })), item('b', doc({ priority: 1, rule: action(
        'b.run') }))
  ]);
  const plan = send(s, 'write');
  assert.deepEqual(plan.actions.map(x => x.id), ['b', 'a', 'join']);
  let b = claim(s, { event_id: 'write', worker: 'w1', lease_seconds: 10 }, 100).item;
  const a = claim(s, { event_id: 'write', worker: 'w2' }, 100).item;
  assert.equal(b.statement_id, 'b');
  assert.equal(a.statement_id, 'a');
  assert.equal(claim(s, { event_id: 'write', worker: 'w3' }, 105).item, null);
  rejects(() => acknowledge(s, { action_id: b.action_id, token: b.token, status: 'succeeded' }, 110), /expired/);
  const again = claim(s, { event_id: 'write', worker: 'w3' }, 110).item;
  assert.notEqual(again.token, b.token);
  assert.equal(again.action_id, b.action_id);
  rejects(() => acknowledge(s, { action_id: b.action_id, token: b.token, status: 'succeeded' }, 111), /token/);
  const ackB = { action_id: again.action_id, token: again.token, status: 'succeeded', result: { n: 7 } };
  assert.equal(acknowledge(s, ackB, 111).replayed, false);
  assert.equal(acknowledge(s, ackB, 200).replayed, true);
  rejects(() => acknowledge(s, { ...ackB, result: { n: 8 } }, 112), /finalized/);
  assert.equal(work(s, 'write').find(x => x.statement_id === 'join').state, 'waiting');
  acknowledge(s, { action_id: a.action_id, token: a.token, status: 'succeeded' }, 112);
  assert.equal(work(s, 'write').at(-1).state, 'ready');
  const c = claim(s, { event_id: 'write', worker: 'w1' }, 113).item;
  assert.equal(c.statement_id, 'join');
  assert.deepEqual(c.inputs.b.result, { n: 7 });
  assert.equal(c.inputs.b.action_id, b.action_id);
  acknowledge(s, { action_id: c.action_id, token: c.token, status: 'succeeded' }, 114);
  assert.ok(work(s, 'write').every(x => x.state === 'succeeded' && !('token' in x)));
  rejects(() => acknowledge(s, { action_id: 'unavailable', token: 'x', status: 'succeeded' }, 115), /unavailable/);
  rejects(() => acknowledge(s, { action_id: 'x', token: 'a', status: 'no' }), /status/);
  rejects(() => work(s, 'none'), /unavailable/);
});
test('failed prerequisites cancel descendants; a false/missing prerequisite is explained and never runs', t => {
  const f = fixture(t),
    s = f.root;
  save(s, ['a', 'b', 'c', 'z'].map((k, i) => item(k, doc({
    rule: action(),
    requires: i && i < 3 ? ['abc' [i - 1]] : [],
    conditionals: i === 0 ? ['ctx.ready == true'] : [],
    priority: i
  }))));
  let p = send(s, 'off', { context: { ready: false } });
  assert.deepEqual(p.actions.map(x => x.id), ['z']);
  assert.deepEqual(p.skipped.map(x => x.id), ['b', 'c']);
  p = send(s, 'on', { context: { ready: true } });
  assert.equal(p.actions.length, 4);
  const job = claim(s, { event_id: 'on', worker: 'w' }).item;
  acknowledge(s, { action_id: job.action_id, token: job.token, status: 'failed', result: 'tests failed' });
  assert.deepEqual(work(s, 'on').map(x => x.state), ['failed', 'cancelled', 'cancelled', 'ready']);
});
test('CEL supports maps, macros, typed numbers, membership and a deciding false masks an unrelated error', () => {
  const vars = bindings({ n: 4, ratio: 0.5, tags: ['ok', 'pass'], obj: { x: 9 }, space: null }, { phase: 'BEFORE' },
    '/', 'acme');
  assert.deepEqual(matches(["ctx.n > 3 && ctx.ratio < 0.75", "ctx.tags.all(t, size(t) > 1)",
    "has(ctx.obj.x) && 'ok' in ctx.tags", "ctx.space == null"
  ], vars), { match: true });
  assert.deepEqual(matches(['ctx.missing == 0', 'false'], vars), { match: false });
  assert.ok(matches(['ctx.missing == 0'], vars).error);
  rejects(() => compile('ctx.n'), /static type/);
  rejects(() => bindings({ n: 2 ** 53 }, {}, '/', 'a'), /Unsafe/);
  let x = {};
  for (let n = 0; n < 45; n++) x = { x };
  rejects(() => bindings(x, {}, '/', 'a'), /nesting/);
});
