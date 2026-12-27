/**
 * Offline upgrade and reconciliation checks. Run with the same PGlite path
 * used for tests/test_migration.mjs. No production configuration is read.
 */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

if (!process.argv[2]) throw new Error('Pass the absolute path to the isolated PGlite runtime.');
const { PGlite } = await import(pathToFileURL(resolve(process.argv[2])).href);
const db = new PGlite();
const readSQL = (file) => readFile(new URL(`../migrations/${file}`, import.meta.url), 'utf8');
const migration = await readSQL('002_refresh.sql');
const rows = async (sql, args) => (await db.query(sql, args)).rows;
const today = (await rows(`SELECT (now() AT TIME ZONE 'America/New_York')::date::text AS ny`))[0].ny;
const day = (offset) => new Date(Date.parse(today) + offset * 86400000).toISOString().slice(0, 10);
const weekday = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', weekday: 'long' });
const event = (number, when = today + 'T17:00:00Z', slug = 'recital') => {
  const link = 'https://www.juilliard.edu/event/' + number + '/' + slug;
  const id = createHash('sha256').update(link + '\n' + when.replace(/Z$/, '+00:00')).digest('hex');
  return { id, title: 'Recital', link, dateTime: when, venue: 'Paul Hall', tags: 'Music',
    dayOfWeek: weekday.format(new Date(when)) };
};
const as = async (role, fn) => {
  await db.exec('SET ROLE ' + role);
  try { return await fn(); } finally { await db.exec('RESET ROLE'); }
};
const publish = (events, { role = 'service_role', start = today, end = day(59), complete = true, pages = 1 } = {}) =>
  as(role, async () => (await rows(
    'SELECT public.reconcile_events_v2($1::jsonb,$2::date,$3::date,$4::boolean,$5::integer) AS result',
    [JSON.stringify(events), start, end, complete, pages],
  ))[0].result);
const status = () => rows('SELECT * FROM public."CalendarRefresh"');
const stored = () => rows('SELECT * FROM public."EventsV2" ORDER BY id');
const legacy = () => rows('SELECT * FROM public."Events"');
const snapshot = async () => ({ events: await stored(), status: await status(), legacy: await legacy() });
const unchangedOnFailure = async (fn, expected) => {
  const before = await snapshot();
  await assert.rejects(fn, expected);
  assert.deepEqual(await snapshot(), before);
};
const denied = { code: '42501' };
const counts = (ack, accepted, writes, replaced, disappeared) => {
  assert.deepEqual(ack, { table: 'EventsV2', upserted: accepted, changed: writes,
    removed: replaced + disappeared, replaced, disappeared, lastSuccessAt: ack.lastSuccessAt });
};

try {
  await db.exec(`
    CREATE ROLE anon NOLOGIN;
    CREATE ROLE authenticated NOLOGIN;
    CREATE ROLE service_role NOLOGIN BYPASSRLS;
    CREATE ROLE outsider NOLOGIN;
    CREATE TABLE public."Events" (id integer PRIMARY KEY, title text NOT NULL);
    INSERT INTO public."Events" VALUES (1, 'Legacy sentinel');
  `);
  const legacyBefore = await legacy();
  await assert.rejects(db.exec(migration), /001_events_v2/);
  await db.exec('ROLLBACK');
  await db.exec(await readSQL('001_events_v2.sql'));
  const initial = Array.from({ length: 10 }, (_, i) => event(i + 1));
  await publish(initial);
  // v1 permitted two different slugs for a single source number and time.
  const historical = day(-500);
  const old = [event(99, historical + 'T17:00:00Z'), event(99, historical + 'T17:00:00Z', 'alias')];
  await publish(old, { start: historical, end: historical });
  const beforeUpgrade = await stored();
  await db.exec('GRANT DELETE ON public."EventsV2" TO outsider; GRANT outsider TO anon');
  await assert.rejects(db.exec(migration), /permissions for anon/);
  await db.exec('ROLLBACK');
  assert.equal((await rows(`SELECT to_regclass('public."CalendarRefresh"') AS result`))[0].result, null);
  await db.exec('REVOKE outsider FROM anon; REVOKE DELETE ON public."EventsV2" FROM outsider');
  await db.exec(migration);
  assert.deepEqual(await stored(), beforeUpgrade);
  assert.deepEqual(await status(), []);
  await unchangedOnFailure(() => publish([old[0]], { start: historical, end: historical }), /Conflicting stored/);
  console.log('PASS upgrade preserves all data, validates prior privileges and never fabricates freshness');

  for (const role of ['anon', 'authenticated', 'outsider']) {
    await unchangedOnFailure(() => publish(initial, { role }), denied);
  }
  await unchangedOnFailure(() => as('outsider', status), denied);
  for (const role of ['anon', 'authenticated', 'service_role']) {
    for (const table of ['"CalendarRefresh"', '"EventsV2"']) {
      for (const statement of [
        `INSERT INTO public.${table} DEFAULT VALUES`, `UPDATE public.${table} SET id = id`,
        `DELETE FROM public.${table}`, `TRUNCATE public.${table}`,
      ]) {
        await unchangedOnFailure(() => as(role, () => db.exec(statement)), denied);
      }
    }
  }
  assert.equal((await rows(`SELECT relrowsecurity FROM pg_class WHERE oid = 'public."CalendarRefresh"'::regclass`))[0].relrowsecurity, true);
  console.log('PASS public read-only access, service-only RPC, no direct table writes');

  const short = await publish(initial, { end: day(58) });
  counts(short, 10, 0, 0, 0);
  assert.equal(short.lastSuccessAt, null);
  assert.deepEqual(await status(), []);
  const daily = await publish(initial);
  counts(daily, 10, 0, 0, 0);
  assert.equal(typeof daily.lastSuccessAt, 'string');
  for (const role of ['anon', 'authenticated', 'service_role']) {
    assert.deepEqual(await as(role, status), [{ id: 1, lastSuccessAt: new Date(daily.lastSuccessAt),
      lastFullSuccessAt: null, startDate: new Date(today), endDate: new Date(day(59)), eventCount: 10, pageCount: 1 }]);
  }
  await publish(initial, { start: day(-20), end: day(363) });
  assert.equal((await status())[0].lastFullSuccessAt, null);
  const full = await publish(initial, { end: day(364) });
  counts(full, 10, 0, 0, 0);
  assert.deepEqual((await status())[0].lastFullSuccessAt, new Date(full.lastSuccessAt));
  await db.exec('SELECT pg_sleep(0.01)');
  const replay = await publish(initial);
  counts(replay, 10, 0, 0, 0);
  assert.ok(Date.parse(replay.lastSuccessAt) > Date.parse(full.lastSuccessAt));
  assert.deepEqual((await status())[0].lastFullSuccessAt, new Date(full.lastSuccessAt));
  assert.deepEqual(await stored(), beforeUpgrade);
  const latest = await status();
  await publish(initial, { start: day(-380), end: day(5) });
  assert.deepEqual(await status(), latest);
  console.log('PASS daily and full date coverage, no-op timestamps, unchanged rows and backfill isolation');

  for (const options of [{ complete: false }, { complete: null }, { pages: 0 }, { pages: 501 },
    { start: day(1), end: today }, { start: null }, { end: day(732) }, { end: 'infinity' }]) {
    await unchangedOnFailure(() => publish(initial, options), /bounded calendar/);
  }
  for (const input of [[], null, {}, [...initial, initial[0]], [...initial, event(1, initial[0].dateTime, 'alias')]]) {
    await unchangedOnFailure(() => publish(input), /empty|array|Duplicate/);
  }
  for (const bad of [
    { id: 'a'.repeat(64) }, { dayOfWeek: 'unknown' }, { tags: null }, { venue: undefined },
    { dateTime: today }, { venue: 'X'.repeat(2001) }, { title: ' ' }, { link: 'https://example.com' },
    event(1, day(60) + 'T17:00:00Z'), event(1, undefined, 'recital?tag=1'),
  ]) {
    await unchangedOnFailure(() => publish([{ ...initial[0], ...bad }, ...initial.slice(1)]), /Invalid event|Every event/);
  }
  await unchangedOnFailure(() => publish([...initial.slice(2), event(100), event(101)]), /10 percent/);
  console.log('PASS incomplete requests, bad fields, duplicate occurrences and more than 10% loss are rejected');

  // Three old hashes change, one performance disappears, and one is added.
  const revised = [
    { ...initial[0], title: 'CANCELED: Recital', venue: 'Morse Hall', tags: 'Music,Free' },
    event(2, undefined, 'new-title'), event(3, today + 'T17:05:00Z'),
    event(4, day(1) + 'T22:30:00Z', 'new-date'), ...initial.slice(5), event(11),
  ];
  await db.exec(`
    CREATE FUNCTION fail_status() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'Deliberate status write failure'; END; $$;
    CREATE TRIGGER fail_refresh BEFORE UPDATE ON public."CalendarRefresh"
      FOR EACH ROW EXECUTE FUNCTION fail_status();
  `);
  await unchangedOnFailure(() => publish(revised), /Deliberate status/);
  await db.exec('DROP TRIGGER fail_refresh ON public."CalendarRefresh"; DROP FUNCTION fail_status()');
  counts(await publish(revised), 10, 5, 3, 1);
  const after = await stored();
  for (const e of revised) {
    const match = after.find((r) => r.id === e.id);
    assert.deepEqual(match, { ...e, dateTime: new Date(e.dateTime), updatedAt: match.updatedAt });
  }
  for (const e of initial.slice(5)) {
    assert.deepEqual(after.find((r) => r.id === e.id), beforeUpgrade.find((r) => r.id === e.id));
  }
  for (const e of initial.slice(1, 5)) assert.ok(!after.some((r) => r.id === e.id));
  counts(await publish(revised), 10, 0, 0, 0);
  assert.deepEqual(await stored(), after);
  console.log('PASS cancellation, rename, reschedule, 10% real removal, changed rows only and atomic rollback');

  const shifted = event(1, today + 'T17:10:00Z');
  const second = event(1, today + 'T21:00:00Z');
  await unchangedOnFailure(() => publish([shifted, second, ...revised.slice(1)]), /Ambiguous/);
  counts(await publish([...revised, second]), 11, 1, 0, 0);
  await unchangedOnFailure(() => publish([shifted, second, ...revised.slice(1)]), /Ambiguous/);
  await unchangedOnFailure(() => publish([shifted, ...revised.slice(1)]), /Ambiguous/);
  const alias = event(1, second.dateTime, 'series');
  counts(await publish([...revised, alias]), 11, 1, 1, 0);
  counts(await publish(revised), 10, 0, 0, 1);
  const later = day(90);
  await publish([event(1, later + 'T17:00:00Z')], { start: later, end: day(500) });
  await unchangedOnFailure(() => publish([shifted, ...revised.slice(1)]), /Ambiguous/);
  counts(await publish(revised), 10, 0, 0, 0);
  console.log('PASS multi-performance changes cannot hide removals or rewrite occurrences outside the window');

  const beforeDST = await status();
  for (const [date, first, last, next] of [
    ['2019-03-10', '2019-03-10T05:00:00Z', '2019-03-11T03:59:59Z', '2019-03-11T04:00:00Z'],
    ['2019-11-03', '2019-11-03T04:00:00Z', '2019-11-04T04:59:59Z', '2019-11-04T05:00:00Z'],
  ]) {
    const window = { start: date, end: date };
    const shows = [event(100, first), event(100, last)];
    counts(await publish(shows, window), 2, 2, 0, 0);
    await unchangedOnFailure(() => publish([...shows, event(100, next)], window), /Invalid event/);
  }
  assert.deepEqual(await status(), beforeDST);
  assert.deepEqual(await legacy(), legacyBefore);
  console.log('PASS New York DST boundaries, legacy table and freshness unaffected by historical imports');
} finally {
  await db.close();
}
