// Builds the standalone stmt archive: bin/stmt plus the tool's runtime files, runnable with Node alone.
// Run it from a stmt checkout, or from tools/stmt/ inside a repository that vendors stmt (whose VENDORED.md stays out of the archive).
//
//   node scripts/package.js [--check stmt-vX.Y.Z] [--out DIR]
//
// Writes <stmt>/generated/stmt-package/stmt-X.Y.Z.tar.gz and SHA256SUMS (or under --out). Only files git tracks go in,
// so the archive is the commit, never whatever else sits in the checkout; tests are left out. Entries are sorted, owned
// by 0:0 and dated at the last commit (or SOURCE_DATE_EPOCH), so the same commit builds the same bytes.
import {spawnSync} from 'node:child_process';
import {chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

const home = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const USAGE = 'usage: node scripts/package.js [--check stmt-vX.Y.Z] [--out DIR]';
const EXCLUDED = new Set(['node_modules', 'test', 'coverage', 'dist', 'scripts', '.gitignore', 'VENDORED.md']);

function command(name, args, input) {
  const result = spawnSync(name, args, {cwd: home, input, maxBuffer: 64 * 1024 * 1024});
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${name}: ${result.stderr.toString().trim() || `exit ${result.status}`}`);
  return result.stdout;
}

function options(argv) {
  const out = new Map();
  for (let i = 0; i < argv.length; i += 2) {
    const key = argv[i], value = argv[i + 1];
    if ((key !== '--check' && key !== '--out') || !value || out.has(key)) throw new Error(USAGE);
    out.set(key, value);
  }
  return out;
}

let stage;
try {
  const {version} = JSON.parse(readFileSync(join(home, 'package.json'), 'utf8'));
  if (!/^\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$/.test(version)) throw new Error('package.json version must be semver');
  const opts = options(process.argv.slice(2));
  const tag = opts.get('--check');
  if (tag !== undefined && tag !== `stmt-v${version}`) throw new Error(`tag ${tag} does not match package version ${version}: expected stmt-v${version}`);
  const epoch = process.env.SOURCE_DATE_EPOCH ?? command('git', ['log', '-1', '--format=%ct']).toString().trim();
  if (!/^\d+$/.test(epoch) || !Number.isSafeInteger(Number(epoch))) throw new Error('SOURCE_DATE_EPOCH must be a non-negative integer');
  process.umask(0o077);
  const output = resolve(opts.get('--out') ?? join(home, 'generated/stmt-package'));
  mkdirSync(output, {recursive: true, mode: 0o700});
  chmodSync(output, 0o700);
  stage = mkdtempSync(join(tmpdir(), 'stmt-package-'));
  const folder = `stmt-${version}`;
  const tracked = command('git', ['ls-files', '--cached', '-z', '--', '.']).toString().split('\0').filter(Boolean);
  const copy = (source, destination = source) => {
    const target = join(stage, folder, destination);
    mkdirSync(dirname(target), {recursive: true, mode: 0o755});
    copyFileSync(join(home, source), target);
    chmodSync(target, source === 'bin/stmt' ? 0o755 : 0o644);
  };
  for (const path of [...new Set(tracked)].sort()) {
    if (path.split('/').some(part => EXCLUDED.has(part))) continue;
    if (existsSync(join(home, path))) copy(path);
  }
  if (!tracked.some(path => path.startsWith('vendor/'))) throw new Error('vendor is not tracked: the CEL runtime would be missing');
  if (existsSync(join(home, 'LICENSE'))) copy('LICENSE');
  const tar = command('tar', ['--sort=name', `--mtime=@${epoch}`, '--owner=0', '--group=0', '--numeric-owner',
    '--mode=u+rwX,go+rX,go-w', '-cf', '-', '-C', stage, folder]);
  const name = `${folder}.tar.gz`;
  const archive = join(output, name);
  writeFileSync(archive, command('gzip', ['-n', '-c'], tar), {mode: 0o600});
  chmodSync(archive, 0o600);
  const digest = command('sha256sum', [archive]).toString().split(/\s+/)[0];
  writeFileSync(join(output, 'SHA256SUMS'), `${digest}  ${name}\n`, {mode: 0o600});
  chmodSync(join(output, 'SHA256SUMS'), 0o600);
  console.log(archive);
} catch (error) {
  console.error(`stmt package: ${error instanceof Error ? error.message : String(error)}`);
  process.exitCode = 1;
} finally {
  if (stage) rmSync(stage, {recursive: true, force: true});
}
