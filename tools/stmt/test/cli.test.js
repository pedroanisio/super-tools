import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { writeFileSync } from 'node:fs';
import { fixture, doc, item, action, gateRule } from './helpers.js';
import { run } from '../src/command.js';
import { convertMarkdown } from '../src/markdown.js';
const cli = fileURLToPath(new URL('../src/cli.js', import.meta.url));

function harness(f) {
  const env = { STMT_DB: f.path, STMT_DOMAIN: 'acme', STMT_SCOPE: '/' };
  return { env, call: (...args) => run(args, env) };
}

function proc(args, env, input) {
  const x = spawnSync(process.execPath, [cli, ...args], { env: { ...process.env, ...env }, input, encoding: 'utf8' });
  assert.equal(x.signal, null);
  return { exit: x.status, body: JSON.parse(x.stdout) };
}

function concurrent(args, env) {
  return new Promise((res, rej) => {
    const p = spawn(process.execPath, [cli, ...args], { env: { ...process.env, ...env }, stdio: ['ignore', 'pipe',
        'inherit'
      ] });
    let out = '';
    p.stdout.on('data', d => out += d);
    p.on('error', rej);
    p.on('close', exit => res({ exit, body: JSON.parse(out) }));
  });
}
test('agent discovers JSON contract, writes stdin, revises and reads the real entry point', t => {
  const f = fixture(t),
    { env, call } = harness(f);
  assert.equal(proc(['--version'], env).body.result.version, '1.0.0');
  assert.equal(proc(['--help'], env).body.result.protocol, 1);
  assert.ok(call().body.result.commands.gate);
  assert.equal(call('init').exit, 0);
  assert.equal(proc(['create', 'rule', '--file', '-'], env, JSON.stringify(doc())).exit, 0);
  assert.equal(call('get', 'rule').body.result.revision, 1);
  assert.equal(call('revise', 'rule', '--if-revision', '1', '--json', JSON.stringify(doc({ statement: 'Next.' })))
    .exit, 0);
  assert.equal(call('get', 'rule', '--revision', '1').body.result.statement, 'Run the checks.');
  assert.equal(call('history', 'rule').body.result.length, 2);
  assert.equal(call('list').body.result.length, 1);
  assert.equal(call('match', '--context', '{}').body.result.errors.length, 0);
  assert.equal(call('resolve').body.result.matched.length, 1);
  assert.equal(call('export').body.result.statements.length, 1);
  assert.equal(call('import', '--json', JSON.stringify(call('export').body)).body.result.statements[0].changed,
    false);
  assert.equal(call('scope-add', '--scope', '/repo').body.result.scope, '/repo');
});
test('JSON, flags, boundaries and storage failures are always machine-readable', t => {
  const f = fixture(t),
    { call, env } = harness(f);
  for (const args of [
      ['nope'],
      ['list', '--strange'],
      ['create'],
      ['work'],
      ['list', 'extra'],
      ['list', '--adopt'],
      ['revise', 'id', '--if-revision', 'x'],
      ['match', '--context', '{}', '--json', '{"context":{}}'],
      ['gate', '--json', '{'],
      ['create', 'a', '--file', 'x', '--json', '{}'],
      ['gate', '--json', '[]'],
      ['get', 'a', '--revision', '-2'],
      ['convert-md'],
      ['convert-md', '--file', '-', '--markdown', '-']
    ]) {
    const r = call(...args);
    assert.equal(r.exit, 2, JSON.stringify(args));
    assert.equal(r.body.ok, false);
  }
  const b = { ...env, STMT_SCOPE: '/repo', STMT_POLICY_MODE: 'consume' };
  call('scope-add', '--scope', '/repo');
  for (const args of [
      ['list', '--scope', '/'],
      ['list', '--scope', '/other'],
      ['list', '--domain', 'else'],
      ['list', '--db', join(f.dir, 'else.db')],
      ['import', '--json', '{}'],
      ['scope-add', '--scope', '/repo/x']
    ])
    assert.equal(run(args, b).exit, 6);
  assert.equal(run(['list'], b).exit, 0);
  assert.equal(run(['list'], { ...env, STMT_POLICY_MODE: 'typo' }).exit, 2);
  assert.equal(call('get', 'missing').body.error.code, 'NOT_FOUND');
  assert.equal(call('import', '--file', join(f.dir, 'missing')).body.error.code, 'INPUT_IO');
  const huge = join(f.dir, 'huge');
  writeFileSync(huge, 'x'.repeat(1048577));
  assert.match(call('import', '--file', huge).body.error.message, /1 MiB/);
  assert.equal(call('import', '--json', 'x'.repeat(1048577)).exit, 2);
  assert.equal(call('gate', '--json', '{"id":"i","operation":"code.write","context":{"n":1e999}}').exit, 2);
  assert.equal(call('gate', '--json', '{"id":"i","operation":"code.write","context":null}').exit, 2);
  assert.deepEqual(call('list', '--category', 'missing').body.result, []);
  assert.equal(call('create', 'max', '--json', JSON.stringify(doc({ ttl_seconds: 253402300799 }))).exit, 2);
  assert.equal(run(['init', '--db', f.dir, '--domain', 'x', '--scope', '/']).exit, 1);
});
test('structured exit codes for block, indeterminate, AFTER, schedule and lease lifecycle', t => {
  const f = fixture(t),
    { call } = harness(f);
  f.add('stop', { rule: gateRule(), conditionals: ['ctx.stop == true'] });
  f.add('act', { rule: action() });
  const json = (cmd, body) => call(cmd, '--json', JSON.stringify(body));
  assert.equal(json('gate', { id: 'a', operation: 'code.write', context: { stop: true } }).exit, 3);
  assert.equal(json('gate', { id: 'b', operation: 'code.write' }).exit, 4);
  assert.equal(call('resolve').exit, 4);
  assert.equal(json('gate', { id: 'c', operation: 'code.write', context: { stop: false } }).exit, 0);
  assert.equal(json('emit', { id: 'd', cause: 'c', operation: 'code.write' }).exit, 0);
  assert.equal(call('event', 'd').body.result.root, 'c');
  assert.equal(call('work', 'd').body.result.length, 1);
  const job = json('claim', { event_id: 'd', worker: 'test' }).body.result.item;
  assert.equal(json('ack', { action_id: job.action_id, token: job.token, status: 'succeeded' }).exit, 0);
  assert.deepEqual(json('tick', { from: 1, until: 2 }).body.result.events, []);
  assert.equal(json('emit', { id: 'd', operation: 'other.op' }).exit, 5);
});
test('Markdown preview preserves Unicode and evidence and round-trips through stdin import', t => {
  const f = fixture(t),
    { call, env } = harness(f),
    file = join(f.dir, 'AGENTS.md');
  const text = '# Instructions\r\n\r\n' + '🚀'.repeat(520) + '\nWrite tests.\n\nReturn JSON.';
  writeFileSync(file, text);
  const options = { prefix: 'agents', owner: { type: 'team', id: 'q' }, category: 'instructions' };
  const v = call('convert-md', '--markdown', file, '--json', JSON.stringify(options));
  assert.equal(v.exit, 0);
  assert.equal(v.body.result.statements.length, 4);
  for (const entry of v.body.result.statements) {
    assert.ok([...entry.document.statement].length <= 512);
    assert.equal(entry.document.rule, null);
    assert.equal(entry.document.evidence[0].ref, 'AGENTS.md');
  }
  assert.equal(call('list').body.result.length, 0);
  const imported = proc(['import', '--file', '-'], env, JSON.stringify(v.body));
  assert.equal(imported.exit, 0);
  assert.equal(imported.body.result.statements.length, 4);
  assert.equal(proc(['import', '--file', '-'], env, JSON.stringify(v.body)).body.result.statements[0].changed,
    false);
  assert.throws(() => convertMarkdown('   ', { ...options, source: 'a' }), /1..1000/);
  assert.equal(proc(['convert-md', '--markdown', '-', '--json', JSON.stringify({ ...options, source: 'SKILL.md' })],
    env, 'Hello').body.result.statements.length, 1);
});
test('two independent CLI processes revise, deliver and claim without duplicate effects', async t => {
  const f = fixture(t),
    { env } = harness(f);
  f.add('effect', { rule: action() });
  const revise = n => ['revise', 'effect', '--if-revision', '1', '--json', JSON.stringify(doc({ rule: action(),
    priority: n }))];
  let pair = await Promise.all([concurrent(revise(2), env), concurrent(revise(3), env)]);
  assert.deepEqual(pair.map(x => x.exit).sort(), [0, 5]);
  const emit = ['emit', '--json', '{"id":"parallel","operation":"code.write"}'];
  pair = await Promise.all([concurrent(emit, env), concurrent(emit, env)]);
  assert.deepEqual(pair.map(x => x.body.result.replayed).sort(), [false, true]);
  const take = n => concurrent(['claim', '--json', JSON.stringify({ event_id: 'parallel', worker: 'w' + n })],
    env);
  pair = await Promise.all([take(1), take(2)]);
  assert.deepEqual(pair.map(x => !!x.body.result.item).sort(), [false, true]);
});
