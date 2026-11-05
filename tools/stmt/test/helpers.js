import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { openStore, save } from '../src/store.js';

export const doc = (extra = {}) => ({ statement: 'Run the checks.', owner: { type: 'team', id: 'ops' },
  category: 'quality', ...extra });
export const trigger = (phase = 'AFTER', operation = 'code.write') => ({ kind: 'EVENT', phase, operation });
export const action = (operation = 'code.check', t = trigger()) => ({ effect: 'ACT', trigger: t,
    action: { operation } });
export const gateRule = () => ({ effect: 'BLOCK', trigger: trigger('BEFORE') });
export const item = (id, document, expected_revision = 0) => ({ id, document, expected_revision });
export function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), 'stmt-test-')),
    path = join(dir, 'a.db'),
    domain = 'acme';
  const root = openStore(path, domain, '/', true);
  const connections = [root];
  t.after(() => { for (const s of connections) s.db.close();
    rmSync(dir, { recursive: true, force: true }); });

  function scope(name, register = true) {
    const s = openStore(path, domain, name, false, false, register);
    connections.push(s);
    return s;
  }
  return { dir, path, domain, root, scope, add: (id, data, at = root) => save(at, [item(id, doc(data))]) };
}
export function rejects(fn, needle) { assert.throws(fn, needle); }
