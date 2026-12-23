// Unit tests for the Analytics page's CSV exports.
//
// Run with: npm run test:ui  (node --test, no test framework dependency)
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  CSV_BOM,
  RESULTS_CSV_HEADER,
  criteriaExportParams,
  criteriaFileName,
  MARK_SHEET_FORMAT,
  describeExportBlocker,
  requestCriteriaExport,
  resultRowsToCsv,
  resultsFileName,
} from '../src/lib/analyticsExport.js';
import { applyFilter, emptyFilter } from '../src/lib/analyticsFilters.js';

function row(overrides) {
  return {
    sessionId: 'c1',
    sessionName: 'Constipation - Ann',
    studentId: 'stu-Ann',
    studentName: 'Ann',
    resultType: 'content',
    scoreTotal: 2,
    scoreMax: 3,
    passFail: 'Pass',
    rootSessionId: 'rec1',
    rootSessionName: 'Constipation',
    rootSessionCreatedAt: '2026-01-10T08:00:00',
    createdAt: '2026-01-11T09:30:00',
    ...overrides,
  };
}

const lines = (csv) => csv.slice(CSV_BOM.length).split('\r\n');

test('the CSV starts with one byte-order mark then the header', () => {
  const csv = resultRowsToCsv([row({})]);
  assert.ok(csv.startsWith(`${CSV_BOM}Recording,`));
  assert.equal(csv.split(CSV_BOM).length, 2);
  assert.equal(lines(csv)[0], RESULTS_CSV_HEADER.join(','));
});

test('a row becomes recording, scored session, student, type, numbers, percent and dates', () => {
  assert.equal(
    lines(resultRowsToCsv([row({})]))[1],
    'Constipation,2026-01-10,Constipation - Ann,Ann,Content,2,3,66.7,Pass,2026-01-11',
  );
});

test('no rows is a header-only file', () => {
  assert.deepEqual(lines(resultRowsToCsv([])), [RESULTS_CSV_HEADER.join(',')]);
});

test('missing score, maximum and result are empty cells, and percent needs a positive maximum', () => {
  const [, nulls, zeroMax] = lines(
    resultRowsToCsv([
      row({ scoreTotal: null, scoreMax: null, passFail: null, createdAt: null, rootSessionCreatedAt: null }),
      row({ scoreTotal: 1, scoreMax: 0 }),
    ]),
  );
  assert.equal(nulls, 'Constipation,,Constipation - Ann,Ann,Content,,,,,');
  assert.equal(zeroMax.split(',').slice(5, 8).join(','), '1,0,');
});

test('a zero score is 0, not empty', () => {
  assert.equal(lines(resultRowsToCsv([row({ scoreTotal: 0 })]))[1].split(',').slice(5, 8).join(','), '0,3,0');
});

test('formula-leading names are neutralised and commas, quotes and unicode survive', () => {
  const line = lines(
    resultRowsToCsv([row({ studentName: '=cmd', rootSessionName: 'A, "B" é', resultType: 'audio_professionalism' })]),
  )[1];
  assert.ok(line.startsWith('"A, ""B"" é",'));
  assert.ok(line.includes(",'=cmd,Audio professionalism,"));
});

test('a deleted recording falls back to its id, as the table does', () => {
  const line = lines(resultRowsToCsv([row({ rootSessionName: null, rootSessionCreatedAt: null })]))[1];
  assert.ok(line.startsWith('rec1,,'));
});

function inZone(tz, run) {
  const previous = process.env.TZ;
  process.env.TZ = tz;
  try {
    return run();
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
}

test('dates and file names are the local day, and the server is told the zone', () => {
  for (const [tz, instant, day] of [
    ['UTC', '2026-11-19T23:30:00.000000Z', '2026-11-19'],
    ['Asia/Kuala_Lumpur', '2026-11-19T23:30:00.000000Z', '2026-11-20'],
    ['America/New_York', '2026-10-31T04:00:00Z', '2026-10-31'], // 00:00 at UTC-4
    ['America/New_York', '2026-11-02T04:59:59.999999Z', '2026-11-01'], // 23:59 at UTC-5, clocks back that day
    ['Australia/Adelaide', '2026-01-10T13:29:59Z', '2026-01-10'], // UTC+10:30
    ['Australia/Adelaide', '2026-01-10T13:30:00Z', '2026-01-11'],
  ]) {
    inZone(tz, () => {
      const cells = lines(resultRowsToCsv([row({ createdAt: instant, rootSessionCreatedAt: instant })]))[1].split(',');
      assert.deepEqual([cells[1], cells[9]], [day, day], `${tz} ${instant}`);
      const now = new Date(instant);
      assert.equal(resultsFileName(now), `osce-results-${day}.csv`);
      assert.equal(criteriaFileName(now), `osce-criteria-${day}.csv`);
      assert.equal(criteriaExportParams(emptyFilter(), { now }).get('timeZone'), tz);
    });
  }
});

test('a browser that cannot name its zone sends none', () => {
  const original = Intl.DateTimeFormat;
  try {
    for (const timeZone of [undefined, 'Etc/Unknown']) {
      Intl.DateTimeFormat = () => ({ resolvedOptions: () => ({ timeZone }) });
      assert.equal(criteriaExportParams(emptyFilter(), { now: NOW }).toString(), 'format=long');
    }
  } finally {
    Intl.DateTimeFormat = original;
  }
});

test('the blocker explains an empty selection and is blank otherwise', () => {
  assert.match(describeExportBlocker(0), /No rows/);
  assert.equal(describeExportBlocker(3), '');
});

const NOW = new Date('2026-03-10T12:00:00Z');
const paramsOf = (filter, layout) => Object.fromEntries([...criteriaExportParams(filter, { layout, now: NOW })].map(([k, v]) => [k, v]));

// Asked each time: the tests above move the process's zone.
const timeZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;
const zoneParam = () => new URLSearchParams({ timeZone: timeZone() }).toString();

test('no filter sends only the layout and the zone, the layout defaulting to long', () => {
  assert.equal(criteriaExportParams(emptyFilter(), { now: NOW }).toString(), `format=long&${zoneParam()}`);
  assert.equal(criteriaExportParams(emptyFilter(), { layout: 'wide', now: NOW }).toString(), `format=wide&${zoneParam()}`);
});

test('recordings repeat and the student is one studentIds value', () => {
  const params = criteriaExportParams({ ...emptyFilter(), sessionIds: ['r1', 'r 2'], studentId: 'stu-Ann' }, { now: NOW });
  assert.deepEqual(params.getAll('rootSessionIds'), ['r1', 'r 2']);
  assert.deepEqual(params.getAll('studentIds'), ['stu-Ann']);
  assert.equal(params.has('from') || params.has('to'), false);
});

test('a preset window sends its exact starting instant and no end', () => {
  assert.equal(paramsOf({ ...emptyFilter(), preset: '7d' }).from, '2026-03-03T12:00:00.000Z');
  assert.equal(paramsOf({ ...emptyFilter(), preset: '30d' }).from, '2026-02-08T12:00:00.000Z');
  assert.equal(paramsOf({ ...emptyFilter(), preset: '7d' }).to, undefined);
});

test('a custom range sends from as local midnight of the first day and to as the last microsecond of the last', () => {
  const custom = { ...emptyFilter(), preset: 'custom' };
  assert.deepEqual(paramsOf({ ...custom, dateFrom: '2026-01-01', dateTo: '2026-01-31' }), {
    format: 'long',
    timeZone: timeZone(),
    from: new Date('2026-01-01T00:00:00').toISOString(),
    to: new Date('2026-01-31T23:59:59.999').toISOString().replace(/Z$/, '999Z'),
  });
  assert.equal(paramsOf({ ...custom, dateTo: '2026-01-31' }).from, undefined);
  assert.equal(paramsOf({ ...custom, dateFrom: '2026-01-01' }).to, undefined);
});

test('a half-typed or invalid date sends nothing rather than failing the download', () => {
  const custom = { ...emptyFilter(), preset: 'custom' };
  assert.deepEqual(paramsOf({ ...custom, dateFrom: 'not a date', dateTo: '' }), { format: 'long', timeZone: timeZone() });
  assert.deepEqual(paramsOf({ ...custom, dateFrom: 'x', dateTo: 'y' }), { format: 'long', timeZone: timeZone() });
});

// What the server does with `from`/`to`: both inclusive, to the microsecond.
function microseconds(text) {
  const [, whole, fraction = ''] = /^(.*?:\d{2})(?:\.(\d+))?Z$/.exec(text);
  return BigInt(Date.parse(`${whole}Z`)) * 1000n + BigInt(fraction.padEnd(6, '0'));
}
function serverKeeps(params, createdAt) {
  const created = microseconds(createdAt);
  return (!params.from || created >= microseconds(params.from)) && (!params.to || created <= microseconds(params.to));
}

test('the sent window keeps exactly the rows the page keeps, in a UTC+8 browser', () => {
  const previous = process.env.TZ;
  process.env.TZ = 'Asia/Singapore';
  try {
    const filter = { ...emptyFilter(), preset: 'custom', dateFrom: '2026-11-20', dateTo: '2026-11-20' };
    const params = paramsOf(filter);
    // 20 November in Singapore runs from 16:00Z on the 19th to 15:59Z on the 20th.
    assert.equal(params.from, '2026-11-19T16:00:00.000Z');
    assert.equal(params.to, '2026-11-20T15:59:59.999999Z');
    const created = [
      '2026-11-19T15:59:59.999Z',
      '2026-11-19T16:00:00.000Z',
      '2026-11-19T23:30:00.000Z',
      '2026-11-20T15:59:59.999Z',
      '2026-11-20T15:59:59.999999Z',
      '2026-11-20T16:00:00.000Z',
    ];
    const rows = created.map((createdAt, index) => row({ sessionId: `s${index}`, rootSessionId: `r${index}`, createdAt }));
    const page = applyFilter(rows, filter).map((r) => r.createdAt);
    const server = created.filter((createdAt) => serverKeeps(params, createdAt));
    assert.deepEqual(page, server);
    assert.deepEqual(page, created.slice(1, 5));
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});

test('a preset window and the page agree on the boundary millisecond', () => {
  const filter = { ...emptyFilter(), preset: '7d' };
  const params = paramsOf(filter);
  const created = ['2026-03-03T11:59:59.999Z', '2026-03-03T12:00:00.000Z', '2026-03-10T12:00:00.000Z'];
  const rows = created.map((createdAt, index) => row({ sessionId: `s${index}`, rootSessionId: `r${index}`, createdAt }));
  assert.deepEqual(
    applyFilter(rows, filter, NOW).map((r) => r.createdAt),
    created.filter((createdAt) => serverKeeps(params, createdAt)),
  );
});

test('every filter shape combined', () => {
  const params = criteriaExportParams(
    { preset: 'custom', dateFrom: '2026-01-01', dateTo: '2026-01-02', sessionIds: ['r1'], studentId: 's1' },
    { layout: 'wide', now: NOW },
  );
  assert.deepEqual(params.getAll('rootSessionIds'), ['r1']);
  assert.deepEqual(params.getAll('studentIds'), ['s1']);
  assert.equal(params.get('format'), 'wide');
  assert.equal(params.get('from'), new Date('2026-01-01T00:00:00').toISOString());
  assert.match(params.get('to'), /^2026-01-0[23]T\d\d:59:59\.999999Z$/);
});

function fakeFetch(response, seen) {
  return async (url, init) => {
    seen.push({ url, init });
    return response;
  };
}

test('requestCriteriaExport returns the blob and the dated file name', async () => {
  const seen = [];
  const blob = new Blob(['x']);
  const { blob: got, fileName } = await requestCriteriaExport(
    { ...emptyFilter(), sessionIds: ['r1'] },
    { layout: 'wide', now: NOW, fetchImpl: fakeFetch({ ok: true, status: 200, blob: async () => blob }, seen) },
  );
  assert.equal(got, blob);
  assert.equal(fileName, 'osce-criteria-2026-03-10.csv');
  assert.equal(seen[0].url, `/api/analytics/export?format=wide&${zoneParam()}&rootSessionIds=r1`);
});

test('the Excel mark sheet is the same request for the selected sessions, saved as .xlsx', async () => {
  const seen = [];
  const { fileName } = await requestCriteriaExport(
    { ...emptyFilter(), sessionIds: ['r1', 'r2'] },
    { layout: MARK_SHEET_FORMAT, now: NOW, fetchImpl: fakeFetch({ ok: true, status: 200, blob: async () => new Blob(['x']) }, seen) },
  );
  assert.equal(fileName, 'osce-mark-sheet-2026-03-10.xlsx');
  assert.equal(seen[0].url, `/api/analytics/export?format=xlsx&${zoneParam()}&rootSessionIds=r1&rootSessionIds=r2`);
});

test('a 422 surfaces the server message as an ApiError', async () => {
  const response = { ok: false, status: 422, json: async () => ({ error: 'Narrow the filter (a date range).' }) };
  await assert.rejects(
    requestCriteriaExport(emptyFilter(), { now: NOW, fetchImpl: fakeFetch(response, []) }),
    (error) => error.message === 'Narrow the filter (a date range).' && error.status === 422,
  );
});

test('an unreadable failure body falls back, and a gateway error says the server is unreachable', async () => {
  const broken = { ok: false, status: 400, json: async () => { throw new Error('not json'); } };
  await assert.rejects(requestCriteriaExport(emptyFilter(), { fetchImpl: fakeFetch(broken, []) }), /Failed to download the marks/);
  const gateway = { ok: false, status: 502, json: async () => ({ error: 'Proxy error' }) };
  await assert.rejects(
    requestCriteriaExport(emptyFilter(), { fetchImpl: fakeFetch(gateway, []) }),
    /Cannot reach the server/,
  );
});
