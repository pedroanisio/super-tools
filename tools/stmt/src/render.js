import { createHash } from 'node:crypto';
import { keys, need, now, stable, string, tags } from './common.js';
import { active } from './store.js';

// A view is a Markdown document generated from the store: a pure function of the visible, active heads and the
// render options, so the same store renders the same bytes and --check can compare them.

const byCodePoint = (a, b) => Buffer.compare(Buffer.from(a), Buffer.from(b));
const iso = seconds => new Date(seconds * 1000).toISOString().replace('.000Z', 'Z');

function options(data) {
  keys(data, ['title', 'categories', 'tags'], 'render options');
  const out = {};
  if (data.title !== undefined) {
    string(data.title, 'title', 256);
    need(!/[\r\n]/.test(data.title), 'title must be one line');
    out.title = data.title;
  }
  if (data.categories !== undefined) {
    need(Array.isArray(data.categories) && data.categories.length >= 1 && data.categories.length <= 64,
      'Expected 1..64 categories');
    data.categories.forEach(c => string(c, 'category', 256));
    need(new Set(data.categories).size === data.categories.length, 'Duplicate category');
    out.categories = [...data.categories].sort(byCodePoint);
  }
  if (data.tags !== undefined) out.tags = tags(data.tags);
  return out;
}

// Inline text for a heading: one line, every ASCII punctuation mark backslash-escaped, so no category or title
// can open a code span, link, HTML tag or comment, or end the banner's comment.
function inline(text) {
  return text.replace(/\s+/gu, ' ').trim().replace(/[!-/:-@[-`{-~]/g, c => '\\' + c);
}

// A code span whose fence is longer than any backtick run inside it.
function code(text) {
  const flat = text.replace(/\r\n|\r|\n/g, ' ');
  const fence = '`'.repeat(Math.max(0, ...(flat.match(/`+/g) ?? []).map(r => r.length)) + 1);
  const pad = flat.startsWith('`') || flat.endsWith('`') ? ' ' : '';
  return fence + pad + flat + pad + fence;
}

// A shell word: bare when it holds only safe characters, single-quoted otherwise.
const word = s => /^[A-Za-z0-9_./:@%+=,-]+$/.test(s) ? s : "'" + s.replaceAll("'", "'\\''") + "'";

function describe(rule) {
  if (rule === null) return [];
  const t = rule.trigger;
  if (rule.effect === 'BLOCK') return ['blocks ' + code(t.operation)];
  const runs = ' runs ' + code(rule.action.operation);
  if (t.kind === 'EVENT') return [t.phase.toLowerCase() + ' ' + code(t.operation) + runs];
  if (t.mode === 'AT') return ['at ' + iso(t.at) + runs];
  if ('interval_seconds' in t) return ['every ' + t.interval_seconds + ' s from ' + iso(t.anchor_at) + runs];
  return ['on cron ' + code(t.cron) + ' in ' + code(t.timezone) + runs];
}

// The lines of a statement that are not inside a CommonMark fenced code block, joined by newlines.
function outsideFences(text) {
  const kept = [];
  let fence = null;
  for (const line of text.split('\n')) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (fence === null) {
      if (marker && !(marker[1][0] === '`' && marker[2].includes('`'))) fence = marker[1];
      else kept.push(line);
    } else if (marker && marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) {
      fence = null;
    }
  }
  return kept.join('\n');
}

function entry(r, scope) {
  const meta = [code(r.id), 'priority ' + r.priority];
  if (r.scope !== scope) meta.push('scope ' + code(r.scope));
  if (r.tags.length) meta.push('tags ' + r.tags.map(code).join(', '));
  meta.push(...describe(r.rule));
  if (r.requires.length) meta.push('requires ' + r.requires.map(code).join(', '));
  if (r.override_key !== null) meta.push('override key ' + code(r.override_key));
  if (r.conditionals.length) meta.push('when ' + r.conditionals.map(code).join(' and '));
  if (r.expires_at !== null) meta.push('expires ' + iso(r.expires_at));
  // The body is indented into the list item: when the next item starts, CommonMark closes any fence or HTML
  // block the statement left open, so one statement cannot swallow the rest of the view.
  const text = r.statement.replace(/\r\n|\r/g, '\n'),
    body = text.split('\n').map(l => l.trim() === '' ? '' : '  ' + l);
  // Markdown closes an open HTML block at the item's end, but the comment itself would still run on in rendered
  // HTML and hide the rest of the view; convert-md produces such halves when it splits a comment at a blank line.
  // Inside a fenced code block a comment marker is code, so only the text outside fences counts.
  const prose = outsideFences(text),
    opened = prose.lastIndexOf('<!--');
  if (opened >= 0 && !prose.includes('-->', opened + 4)) body.push('  -->');
  return ['- ' + meta.join(' · '), '', ...body, ''];
}

// Drop a head that can never apply: an earlier head in precedence order shares its override_key and has no
// conditions, so it wins every resolution this one could take part in. A conditional winner keeps both.
function reachable(rows) {
  const settled = new Set();
  return rows.filter(r => {
    if (r.override_key === null) return true;
    if (settled.has(r.override_key)) return false;
    if (r.conditionals.length === 0) settled.add(r.override_key);
    return true;
  });
}

export function render(store, data, time = now()) {
  const opts = options(data);
  const rows = reachable(active(store, time)).filter(r =>
    (opts.categories === undefined || opts.categories.includes(r.category)) &&
    (opts.tags ?? []).every(t => r.tags.includes(t)));
  const sections = new Map();
  for (const r of rows) {
    if (!sections.has(r.category)) sections.set(r.category, []);
    sections.get(r.category).push(r);
  }
  const json = stable(opts).replace(/[<>&]/g, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
  const command = ['stmt', 'render', '--domain', store.domain, '--scope', store.scope, '--json', json].map(word)
    .join(' ');
  const lines = [
    '<!-- Generated by stmt render from the rule store. Do not edit this file: revise the statements, then regenerate it. -->',
    '<!-- Regenerate: ' + command + ' --out FILE -->',
    '<!-- Check: ' + command + ' --check FILE -->',
    '',
    '# ' + inline(opts.title ?? 'Rules'),
    ''
  ];
  const ids = [];
  for (const category of [...sections.keys()].sort(byCodePoint)) {
    lines.push('## ' + inline(category), '');
    for (const r of sections.get(category)) {
      lines.push(...entry(r, store.scope));
      ids.push(r.id);
    }
  }
  if (!ids.length) lines.push('_No statements match._', '');
  const markdown = lines.join('\n');
  return { markdown, sha256: createHash('sha256').update(markdown).digest('hex'), ids };
}
