import test from 'node:test';
import assert from 'node:assert/strict';
import { AgentHost } from '../src/adapter.js';
import { fixture, doc, item, action, gateRule, trigger } from './helpers.js';
import { save } from '../src/store.js';
import { deliver, inspect } from '../src/events.js';
import { work } from '../src/work.js';

test(
  'host boots in scoped consume mode, enforces a veto, reuses event output after restart, and passes dependency results',
  async t => {
    const f = fixture(t),
      log = [];
    const handlers = {
      'code.write': ({ idempotency_key }) => { log.push(idempotency_key); return { bytes: 42 }; },
      'code.check': ({ idempotency_key }) => { log.push(idempotency_key); return { passed: 7 }; },
      'report.publish': ({ inputs }) => ({ total: inputs.tests.result.passed })
    };
    const config = { db: f.path, domain: f.domain, scope: '/', handlers };
    save(f.root, [item('block', doc({ rule: gateRule(), conditionals: ['!ctx.reviewed'] })),
      item('tests', doc({ rule: action(), conditionals: ['event.result.bytes == 42'] })),
      item('report', doc({ rule: action('report.publish'), requires: ['tests'] }))
    ]);
    const h = new AgentHost(config);
    assert.equal(h.instructions().complete, false);
    assert.throws(() => h.call('create', { key: 'a', data: doc() }), /authoring/);
    const attempt = { id: 'w1', operation: 'code.write', context: { reviewed: false } };
    assert.equal((await h.perform(attempt)).status, 'BLOCK');
    assert.equal(log.length, 0);
    const request = { ...attempt, id: 'w2', context: { reviewed: true } };
    const passed = await h.perform(request);
    assert.equal(passed.status, 'succeeded');
    assert.deepEqual(passed.result, { bytes: 42 });
    assert.equal(log.length, 1);
    const replay = await new AgentHost(config).perform(request);
    assert.equal(replay.replayed, true);
    assert.equal(log.length, 1);
    const e = passed.after.event_id;
    assert.equal((await h.runNext(e, 'w')).item, 'tests');
    assert.equal(log[1], passed.after.actions[0].action_id);
    const join = await h.runNext(e, 'w');
    assert.equal(join.run.result.total, 7);
    assert.equal(await h.runNext(e, 'w'), null);
    assert.equal(work(f.root, e).at(-1).state, 'succeeded');
    assert.equal(inspect(f.root, join.run.after.event_id).root, passed.gate.event_id);
    await assert.rejects(() => h.perform({ id: 'x', operation: 'missing.fn' }), /No registered handler/);
    assert.throws(() => new AgentHost({ ...config, handlers: { 'a.b': 42 } }), /function/);
  });
test('worker veto cancels dependents and a thrown external handler leaves a retryable lease', async t => {
  const f = fixture(t),
    h = new AgentHost({ db: f.path, domain: f.domain, scope: '/', handlers: { 'fail.run': () => { throw new Error(
            'offline'); } } });
  save(f.root, [item('bad', doc({ rule: action('forbid.run') })), item('block', doc({ rule: { effect: 'BLOCK',
        trigger: trigger('BEFORE', 'forbid.run') } })),
    item('slave', doc({ rule: action('child.run'), requires: ['bad'] })), item('fail', doc({ rule: action(
        'fail.run'), priority: 4 }))
  ]);
  deliver(f.root, 'AFTER', { operation: 'code.write', id: 'request' });
  const run = await h.runNext('request', 'w');
  assert.equal(run.run.status, 'BLOCK');
  assert.equal(work(f.root, 'request').find(x => x.statement_id === 'slave').state, 'cancelled');
  await assert.rejects(() => h.runNext('request', 'w'), /offline/);
  assert.equal(work(f.root, 'request').find(x => x.statement_id === 'fail').state, 'leased');
});
