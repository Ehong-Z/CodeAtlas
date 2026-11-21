import { cp, lstat, mkdir, readdir, realpath, unlink } from 'node:fs/promises';
import { dirname, isAbsolute, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const consoleRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const projectRoot = resolve(consoleRoot, '..');
const actualProject = await realpath(projectRoot);
const actualConsole = await realpath(consoleRoot);
const actualWeb = await realpath(join(actualProject, 'app', 'web'));
if (actualConsole !== join(actualProject, 'console')) throw new Error('Console directory must remain inside its project.');
if (actualWeb !== join(actualProject, 'app', 'web')) throw new Error('Refusing to stage outside the project app/web directory.');
const source = join(actualConsole, 'dist');
const target = join(actualWeb, 'static');
const sourceAssets = join(source, 'assets');
const targetAssets = join(target, 'assets');

async function verifyTree(path, { allowMissing = false, requireDirectory = false } = {}) {
  const metadata = await lstat(path).catch(error => {
    if (error.code === 'ENOENT' && allowMissing) return null;
    throw error;
  });
  if (!metadata) return;
  if (metadata.isSymbolicLink() || (requireDirectory && !metadata.isDirectory())) throw new Error(`Unsafe build path: ${path}`);
  const actualPath = await realpath(path);
  const projectRelative = relative(actualProject, actualPath);
  if (actualPath !== path || projectRelative.startsWith('..') || isAbsolute(projectRelative)) throw new Error(`Build path escaped its project: ${path}`);
  if (metadata.isDirectory()) {
    for (const entry of await readdir(path)) await verifyTree(join(path, entry));
  } else if (!metadata.isFile()) throw new Error(`Build path must be a regular file or directory: ${path}`);
}

await verifyTree(source, { requireDirectory: true });
await verifyTree(sourceAssets, { requireDirectory: true });
await verifyTree(target, { allowMissing: true, requireDirectory: true });
await verifyTree(targetAssets, { allowMissing: true, requireDirectory: true });
await mkdir(target, { recursive: true });
await cp(source, target, { recursive: true, force: true, dereference: false });
await verifyTree(target, { requireDirectory: true });
const currentAssets = new Set(await readdir(sourceAssets));
for (const entry of await readdir(targetAssets, { withFileTypes: true })) {
  if (!entry.isFile() || !/^index-[A-Za-z0-9_-]+\.(?:js|css)$/.test(entry.name) || currentAssets.has(entry.name)) continue;
  const obsolete = join(targetAssets, entry.name);
  const metadata = await lstat(obsolete);
  if (!metadata.isFile() || metadata.isSymbolicLink() || await realpath(obsolete) !== obsolete) throw new Error(`Unsafe obsolete asset: ${obsolete}`);
  await unlink(obsolete);
  console.log(`Removed obsolete generated asset: ${entry.name}`);
}
console.log(`Staged console build: ${target}`);
