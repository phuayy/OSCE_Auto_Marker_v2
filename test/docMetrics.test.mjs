// The architecture docs describe invariants, not measurements.
//
// CLAUDE.md once carried the dashboard's line count, its `useState` count, two
// cyclomatic complexities and the entry chunk's size in kB. Every one of them
// was out of date within a few PRs (the entry chunk documented at 105 kB was
// 214 kB; the "3,428-line, 62 `useState`" dashboard was neither), because a
// number measured from code is owned by the code and no PR that changes the
// code edits the prose. What the docs keep is the claim the number illustrated
// and the command that measures it today:
//
//   entry chunk / vendor chunk sizes  ->  npm run build
//   a file's length                   ->  wc -l <file>
//   a component's complexity          ->  npx eslint --rule '{"complexity": ["warn", 50]}' <file>
//
// The split itself is held structurally by test/bundleSplit.test.mjs, which is
// why no size needs writing down.
//
// Run with: npm run test:ui
import assert from 'node:assert/strict';
import test from 'node:test';
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('../', import.meta.url));

// Shapes of a number measured from source or from a build. Configuration
// values ("the 8 MB part", "16 MiB", "~5 GB") are not measurements and are not
// matched; CLAUDE.md carries all three, so a pattern that grew too greedy fails
// here at once. `\s` spans a line break, because prose wraps between a number
// and its unit ("cyclomatic complexity\n101").
const MEASURED_METRICS = [
  ['bundle size', /\b\d[\d,]*(?:\.\d+)?\s*kB\b/g],
  ['file length', /\b\d[\d,]*[\s-]lines?\b/g],
  ['cyclomatic complexity', /\bcomplexity(?:\s+of)?\s+\d+/gi],
  ['hook count', /\b\d+\s+`use[A-Z]\w*`/g],
];

function markdownFiles() {
  const files = ['CLAUDE.md', 'README.md'].map((name) => join(ROOT, name)).filter(existsSync);
  const walk = (dir) => {
    for (const name of readdirSync(dir)) {
      const path = join(dir, name);
      if (statSync(path).isDirectory()) walk(path);
      else if (name.endsWith('.md')) files.push(path);
    }
  };
  const docs = join(ROOT, 'docs');
  if (existsSync(docs)) walk(docs);
  return files;
}

function measuredMetrics(path) {
  const text = readFileSync(path, 'utf8');
  return MEASURED_METRICS.flatMap(([kind, pattern]) =>
    [...text.matchAll(pattern)].map((match) => {
      const line = text.slice(0, match.index).split('\n').length;
      return `${relative(ROOT, path)}:${line} ${kind} "${match[0].replace(/\s+/g, ' ')}"`;
    }),
  );
}

test('the architecture docs state no metric measured from the code', () => {
  const files = markdownFiles();
  assert.ok(files.some((path) => path.endsWith('CLAUDE.md')), 'CLAUDE.md is scanned');
  const found = files.flatMap(measuredMetrics);
  assert.deepEqual(
    found,
    [],
    'A measured number goes stale as soon as the code moves. State the claim and the command ' +
      'that measures it (npm run build, wc -l, eslint --rule complexity) instead:\n' +
      found.join('\n'),
  );
});
