// Unit tests for the analytics page's filter model.
//
// Run with: npm run test:ui  (node --test, no test framework dependency)
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  applyFilter,
  buildFilterCatalog,
  describeSessionSelection,
  emptyFilter,
  filterWindow,
  patchFilter,
  presetRange,
  reconcileFilter,
  rootSessionOf,
  studentOptions,
  toggleSession,
} from '../src/lib/analyticsFilters.js';

// What /api/analytics/assessments returns for one long recording split into
// two clips, one standard session, and one clip whose parent is gone.
function row(overrides) {
  return {
    resultType: 'content',
    status: 'completed',
    scoreTotal: 2,
    scoreMax: 3,
    passFail: 'Pass',
    workflow: 'long',
    ...overrides,
  };
}

const RECORDING = {
  rootSessionId: 'recording-1',
  rootSessionName: 'Constipation run 1',
  rootSessionCreatedAt: '2026-09-01T09:00:00Z',
  parentSessionId: 'recording-1',
};

const ROWS = [
  row({ ...RECORDING, sessionId: 'child-1', sessionName: 'Constipation run 1 - Clip 1', studentId: 'stu-1', studentName: 'Constipation run 1 - Clip 1', createdAt: '2026-09-01T10:00:00Z' }),
  row({ ...RECORDING, sessionId: 'child-1', sessionName: 'Constipation run 1 - Clip 1', studentId: 'stu-1', studentName: 'Constipation run 1 - Clip 1', createdAt: '2026-09-01T10:00:00Z', resultType: 'communication', scoreTotal: 9, scoreMax: 21, passFail: 'Fail' }),
  row({ ...RECORDING, sessionId: 'child-2', sessionName: 'Constipation run 1 - Clip 2', studentId: 'stu-2', studentName: 'Constipation run 1 - Clip 2', createdAt: '2026-09-01T10:30:00Z' }),
  row({
    sessionId: 'standard-1',
    sessionName: 'Asthma run 3',
    rootSessionId: 'standard-1',
    rootSessionName: 'Asthma run 3 (renamed)',
    rootSessionCreatedAt: '2026-09-03T08:00:00Z',
    parentSessionId: null,
    workflow: 'standard',
    studentId: 'stu-3',
    studentName: 'Asthma run 3',
    createdAt: '2026-09-03T08:10:00Z',
  }),
  row({
    sessionId: 'orphan-1',
    sessionName: 'Gone run - Clip 1',
    rootSessionId: 'recording-gone',
    rootSessionName: null,
    rootSessionCreatedAt: null,
    parentSessionId: 'recording-gone',
    studentId: 'stu-4',
    studentName: 'Gone run - Clip 1',
    createdAt: '2026-08-20T12:00:00Z',
  }),
];

const CATALOG = buildFilterCatalog(ROWS);

/* ---------- which recording a row belongs to ---------- */

test('a clip child belongs to its recording, named by the API', () => {
  assert.deepEqual(rootSessionOf(ROWS[0]), {
    id: 'recording-1',
    name: 'Constipation run 1',
    createdAt: '2026-09-01T09:00:00Z',
  });
});

test('a standard session is its own recording, under its live name', () => {
  assert.deepEqual(rootSessionOf(ROWS[3]), {
    id: 'standard-1',
    name: 'Asthma run 3 (renamed)',
    createdAt: '2026-09-03T08:00:00Z',
  });
});

test('a child whose parent is gone is still grouped under the parent id, never under its own name', () => {
  // Reporting the clip's own name as the recording would let one clip pose as
  // a whole session in the filter.
  assert.deepEqual(rootSessionOf(ROWS[4]), { id: 'recording-gone', name: 'recording-gone', createdAt: null });
});

test('rows from an older API without root fields still group by parent', () => {
  const legacyChild = { sessionId: 'c', sessionName: 'P - Clip', parentSessionId: 'p', createdAt: '2026-01-01T00:00:00Z' };
  const legacyStandard = { sessionId: 's', sessionName: 'Solo', parentSessionId: null, createdAt: '2026-01-02T00:00:00Z' };
  assert.deepEqual(rootSessionOf(legacyChild), { id: 'p', name: 'p', createdAt: null });
  assert.deepEqual(rootSessionOf(legacyStandard), { id: 's', name: 'Solo', createdAt: '2026-01-02T00:00:00Z' });
});

/* ---------- the catalog behind the controls ---------- */

test('the session control lists each recording once, newest first, with the students under it', () => {
  assert.deepEqual(
    CATALOG.sessions.map((session) => [session.id, session.name, session.studentIds]),
    [
      ['standard-1', 'Asthma run 3 (renamed)', ['stu-3']],
      ['recording-1', 'Constipation run 1', ['stu-1', 'stu-2']],
      ['recording-gone', 'recording-gone', ['stu-4']],
    ],
  );
});

test('the student control lists each scored subject once, by name', () => {
  assert.deepEqual(
    CATALOG.students.map((student) => student.id),
    ['stu-3', 'stu-1', 'stu-2', 'stu-4'],
  );
});

test('a student with no name is listed by id', () => {
  const catalog = buildFilterCatalog([row({ sessionId: 's', studentId: 'stu-x', studentName: '' })]);
  assert.deepEqual(catalog.students, [{ id: 'stu-x', name: 'stu-x' }]);
});

/* ---------- the cascade: sessions narrow students ---------- */

test('with no session chosen every student is on offer', () => {
  assert.equal(studentOptions(CATALOG, []), CATALOG.students);
});

test('choosing a recording offers only the students scored under it', () => {
  assert.deepEqual(
    studentOptions(CATALOG, ['recording-1']).map((student) => student.id),
    ['stu-1', 'stu-2'],
  );
});

test('choosing several recordings offers the union of their students', () => {
  assert.deepEqual(
    studentOptions(CATALOG, ['recording-1', 'standard-1']).map((student) => student.id),
    ['stu-3', 'stu-1', 'stu-2'],
  );
});

test('an unknown session id offers no students', () => {
  assert.deepEqual(studentOptions(CATALOG, ['nope']), []);
});

test('selecting a session that does not contain the chosen student clears the student', () => {
  const before = { ...emptyFilter(), studentId: 'stu-3' };
  const after = patchFilter(before, { sessionIds: ['recording-1'] }, CATALOG);
  assert.deepEqual(after.sessionIds, ['recording-1']);
  assert.equal(after.studentId, '');
});

test('selecting a session that does contain the chosen student keeps it', () => {
  const before = { ...emptyFilter(), studentId: 'stu-2' };
  const after = patchFilter(before, { sessionIds: ['recording-1'] }, CATALOG);
  assert.equal(after.studentId, 'stu-2');
});

test('deselecting the last session widens the student list without touching the student', () => {
  const before = { ...emptyFilter(), sessionIds: ['recording-1'], studentId: 'stu-2' };
  const after = patchFilter(before, { sessionIds: [] }, CATALOG);
  assert.deepEqual(after.sessionIds, []);
  assert.equal(after.studentId, 'stu-2');
});

test('toggling a session in then out round-trips the selection', () => {
  const none = emptyFilter();
  const one = toggleSession(none, 'recording-1', CATALOG);
  assert.deepEqual(one.sessionIds, ['recording-1']);
  const two = toggleSession(one, 'standard-1', CATALOG);
  assert.deepEqual(two.sessionIds, ['recording-1', 'standard-1']);
  const back = toggleSession(toggleSession(two, 'recording-1', CATALOG), 'standard-1', CATALOG);
  assert.deepEqual(back.sessionIds, []);
});

test('toggling away the session that offered the chosen student clears the student', () => {
  const start = patchFilter({ ...emptyFilter(), sessionIds: ['recording-1', 'standard-1'] }, { studentId: 'stu-3' }, CATALOG);
  assert.equal(start.studentId, 'stu-3');
  const after = toggleSession(start, 'standard-1', CATALOG);
  assert.deepEqual(after.sessionIds, ['recording-1']);
  assert.equal(after.studentId, '');
});

test('a student not on offer cannot be written even directly', () => {
  const scoped = { ...emptyFilter(), sessionIds: ['recording-1'] };
  assert.equal(patchFilter(scoped, { studentId: 'stu-3' }, CATALOG).studentId, '');
  assert.equal(patchFilter(emptyFilter(), { studentId: 'stu-3' }, CATALOG).studentId, 'stu-3');
});

/* ---------- reconciling a stored filter against fresh data ---------- */

test('a filter that already fits the data is returned as the same object', () => {
  const filter = { ...emptyFilter(), sessionIds: ['recording-1'], studentId: 'stu-1' };
  assert.equal(reconcileFilter(filter, CATALOG), filter);
});

test('a recording deleted since the last refresh is dropped from the selection', () => {
  const filter = { ...emptyFilter(), sessionIds: ['recording-1', 'deleted'] };
  assert.deepEqual(reconcileFilter(filter, CATALOG).sessionIds, ['recording-1']);
});

test('a student deleted since the last refresh is dropped', () => {
  const filter = { ...emptyFilter(), studentId: 'stu-deleted' };
  assert.equal(reconcileFilter(filter, CATALOG).studentId, '');
});

test('losing the selected recording widens to all sessions rather than filtering to nothing', () => {
  const filter = { ...emptyFilter(), sessionIds: ['deleted'], studentId: 'stu-3' };
  const after = reconcileFilter(filter, CATALOG);
  assert.deepEqual(after.sessionIds, []);
  // ...and with the scope gone, the student is on offer again and survives.
  assert.equal(after.studentId, 'stu-3');
});

test('reconciling never touches the date part of the filter', () => {
  const filter = { preset: 'custom', dateFrom: '2026-09-01', dateTo: '2026-09-02', sessionIds: ['deleted'], studentId: '' };
  const after = reconcileFilter(filter, CATALOG);
  assert.equal(after.preset, 'custom');
  assert.equal(after.dateFrom, '2026-09-01');
  assert.equal(after.dateTo, '2026-09-02');
});

/* ---------- the control's label ---------- */

test('the session control names one chosen recording and counts several', () => {
  assert.equal(describeSessionSelection(emptyFilter(), CATALOG), 'All sessions');
  assert.equal(describeSessionSelection({ ...emptyFilter(), sessionIds: ['recording-1'] }, CATALOG), 'Constipation run 1');
  assert.equal(describeSessionSelection({ ...emptyFilter(), sessionIds: ['recording-1', 'standard-1'] }, CATALOG), '2 selected');
  assert.equal(describeSessionSelection({ ...emptyFilter(), sessionIds: ['unknown'] }, CATALOG), '1 selected');
});

/* ---------- what the charts are drawn from ---------- */

test('selecting a recording keeps every clip scored under it', () => {
  const rows = applyFilter(ROWS, { ...emptyFilter(), sessionIds: ['recording-1'] });
  assert.deepEqual(rows.map((r) => `${r.sessionId}/${r.resultType}`), ['child-1/content', 'child-1/communication', 'child-2/content']);
});

test('selecting a recording and one of its students keeps only that student', () => {
  const rows = applyFilter(ROWS, { ...emptyFilter(), sessionIds: ['recording-1'], studentId: 'stu-2' });
  assert.deepEqual(rows.map((r) => r.sessionId), ['child-2']);
});

test('a standard session is selected by its own id', () => {
  const rows = applyFilter(ROWS, { ...emptyFilter(), sessionIds: ['standard-1'] });
  assert.deepEqual(rows.map((r) => r.sessionId), ['standard-1']);
});

test('the orphaned clip is selectable under its missing parent', () => {
  const rows = applyFilter(ROWS, { ...emptyFilter(), sessionIds: ['recording-gone'] });
  assert.deepEqual(rows.map((r) => r.sessionId), ['orphan-1']);
});

test('an empty selection keeps everything', () => {
  assert.equal(applyFilter(ROWS, emptyFilter()).length, ROWS.length);
});

test('date presets window on when the assessment was recorded', () => {
  const now = new Date('2026-09-04T00:00:00Z');
  assert.deepEqual(
    applyFilter(ROWS, { ...emptyFilter(), preset: '7d' }, now).map((r) => r.sessionId),
    ['child-1', 'child-1', 'child-2', 'standard-1'],
  );
  assert.equal(presetRange('all', now), null);
  assert.equal(presetRange('custom', now), null);
  assert.equal(presetRange('30d', now).toISOString(), '2026-08-05T00:00:00.000Z');
});

test('a custom range is inclusive of its last day', () => {
  const rows = applyFilter(ROWS, { ...emptyFilter(), preset: 'custom', dateFrom: '2026-09-03', dateTo: '2026-09-03' });
  assert.deepEqual(rows.map((r) => r.sessionId), ['standard-1']);
});

test('a row with no date is excluded by any window but kept by "all time"', () => {
  const undated = row({ sessionId: 'x', studentId: 'stu-x', createdAt: null });
  assert.equal(applyFilter([undated], { ...emptyFilter(), preset: '7d' }).length, 0);
  assert.equal(applyFilter([undated], { ...emptyFilter(), preset: 'custom', dateTo: '2026-09-03' }).length, 0);
  assert.equal(applyFilter([undated], emptyFilter()).length, 1);
});

test('a 23:30Z row is judged on its UTC instant in a UTC+8 browser, as the server judges it', () => {
  const previous = process.env.TZ;
  process.env.TZ = 'Asia/Singapore';
  try {
    // The server stamps every analytics timestamp with Z (naive SQLite values
    // are UTC). Without the Z this string would be read as 23:30 *local*.
    const late = row({ sessionId: 'late', rootSessionId: 'late', createdAt: '2026-01-10T23:30:00Z' });
    const early = row({ sessionId: 'early', rootSessionId: 'early', createdAt: '2026-01-10T10:00:00Z' });
    assert.equal(new Date(late.createdAt).getTime(), Date.UTC(2026, 0, 10, 23, 30));
    const filter = { ...emptyFilter(), preset: 'custom', dateFrom: '2026-01-10', dateTo: '2026-01-10' };
    const { from, to } = filterWindow(filter);
    const serverKeeps = (r) => {
      const created = Date.parse(r.createdAt);
      return created >= from.getTime() && created <= to.getTime();
    };
    const page = applyFilter([late, early], filter).map((r) => r.sessionId);
    assert.deepEqual(page, [late, early].filter(serverKeeps).map((r) => r.sessionId));
    // The end of 10 January in Singapore is 15:59 UTC: the late row belongs to the 11th there.
    assert.deepEqual(page, ['early']);
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});

// A custom range names whole days of the examiner's own calendar: from local
// midnight of the first to the last millisecond of the last. The start used to
// be read as UTC midnight (`new Date('YYYY-MM-DD')`) while the end was local, so
// outside UTC the window was neither the typed days nor UTC days.
function inTimeZone(tz, body) {
  const previous = process.env.TZ;
  process.env.TZ = tz;
  try {
    body();
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
}

test('a custom range keeps the morning of its first local day, east of UTC', () => {
  inTimeZone('Asia/Singapore', () => {
    // 07:30 on 20 Nov in Singapore is 23:30Z on the 19th.
    const morning = row({ sessionId: 'morning', rootSessionId: 'morning', createdAt: '2026-11-19T23:30:00Z' });
    const evening = row({ sessionId: 'evening', rootSessionId: 'evening', createdAt: '2026-11-19T15:30:00Z' });
    const filter = { ...emptyFilter(), preset: 'custom', dateFrom: '2026-11-20', dateTo: '2026-11-20' };
    assert.equal(filterWindow(filter).from.toISOString(), '2026-11-19T16:00:00.000Z');
    assert.deepEqual(applyFilter([morning, evening], filter).map((r) => r.sessionId), ['morning']);
  });
});

test('a custom range leaves out the evening before its first local day, west of UTC', () => {
  inTimeZone('America/New_York', () => {
    // 20:00 on 19 Nov in New York is 01:00Z on the 20th.
    const before = row({ sessionId: 'before', rootSessionId: 'before', createdAt: '2026-11-20T01:00:00Z' });
    const during = row({ sessionId: 'during', rootSessionId: 'during', createdAt: '2026-11-20T06:00:00Z' });
    const filter = { ...emptyFilter(), preset: 'custom', dateFrom: '2026-11-20', dateTo: '2026-11-20' };
    const { from, to } = filterWindow(filter);
    assert.equal(from.toISOString(), '2026-11-20T05:00:00.000Z');
    assert.equal(to.toISOString(), '2026-11-21T04:59:59.999Z');
    assert.deepEqual(applyFilter([before, during], filter).map((r) => r.sessionId), ['during']);
  });
});

test('consecutive custom days leave no gap where clocks fall back at midnight', () => {
  inTimeZone('America/Santiago', () => {
    // Chile leaves summer time at 24:00 on 4 Apr 2026, so 23:00-23:59 happens
    // twice; a day ending at 23:59:59.999 left its second pass out of both days.
    const day = (date) => filterWindow({ ...emptyFilter(), preset: 'custom', dateFrom: date, dateTo: date });
    assert.equal(day('2026-04-05').from.getTime() - day('2026-04-04').to.getTime(), 1);
    // 00:00 on 6 Sep does not exist (spring forward); the day starts at 01:00.
    assert.equal(day('2026-09-06').from.getTime() - day('2026-09-05').to.getTime(), 1);
    const repeatedHour = row({ sessionId: 'late', rootSessionId: 'late', createdAt: '2026-04-05T03:30:00Z' });
    assert.deepEqual(applyFilter([repeatedHour], { ...emptyFilter(), preset: 'custom', dateFrom: '2026-04-04', dateTo: '2026-04-04' }).map((r) => r.sessionId), ['late']);
  });
});

test('a half-typed custom day is no bound at all', () => {
  const kept = row({ sessionId: 'a', rootSessionId: 'a', createdAt: '2026-11-20T06:00:00Z' });
  for (const typed of ['2026-11-2', 'garbage']) {
    const filter = { ...emptyFilter(), preset: 'custom', dateFrom: typed, dateTo: typed };
    assert.deepEqual(applyFilter([kept], filter).map((r) => r.sessionId), ['a']);
  }
});
