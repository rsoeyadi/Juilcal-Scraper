/** Offline registry, lifecycle, and access checks for migration 003. */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

if (!process.argv[2]) throw new Error('Pass the absolute path to the isolated PGlite runtime.');
const { PGlite } = await import(pathToFileURL(resolve(process.argv[2])).href);
const db = new PGlite();
const sql = (file) => readFile(new URL('../migrations/' + file, import.meta.url), 'utf8');
const migration = await sql('003_occurrences.sql');
const rows = async (query, args) => (await db.query(query, args)).rows;
const as = async (role, fn) => {
  await db.exec('SET ROLE ' + role);
  try { return await fn(); } finally { await db.exec('RESET ROLE'); }
};
const today = (await rows("SELECT (now() AT TIME ZONE 'America/New_York')::date::text AS ny"))[0].ny;
const day = (offset) => new Date(Date.parse(today) + offset * 86400000).toISOString().slice(0, 10);
const weekday = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', weekday: 'long' });
function event(number, dateTime = today + 'T16:00:00Z', slug = 'cello') {
  const link = 'https://www.juilliard.edu/event/' + number + '/' + slug;
  const id = createHash('sha256').update(link + '\n' + dateTime.replace(/Z$/, '+00:00')).digest('hex');
  return { id, link, dateTime, title: 'Cello', tags: 'Music,Free,Recital', venue: 'Paul Hall',
    dayOfWeek: weekday.format(new Date(dateTime)) };
}
const publish = (input, { role = 'service_role', start = today, end = day(59), complete = true } = {}) =>
  as(role, async () => (await rows('SELECT public.reconcile_events_v2($1::jsonb,$2::date,$3::date,$4::boolean,1) AS ack',
    [JSON.stringify(input), start, end, complete]))[0].ack);
const events = () => rows('SELECT * FROM public."EventsV2" ORDER BY id');
const status = () => rows('SELECT * FROM public."CalendarRefresh"');
const registry = () => rows('SELECT * FROM public."EventOccurrences" ORDER BY id');
const aliases = () => rows('SELECT * FROM public."EventAliases" ORDER BY id');
const changes = () => rows('SELECT * FROM juilcal_internal.occurrence_changes ORDER BY public_id, revision');
const review = () => rows('SELECT * FROM juilcal_internal.occurrence_review ORDER BY public_id');
const occurrence = async (hash) => (await rows(
  'SELECT o.* FROM public."EventAliases" a JOIN public."EventOccurrences" o USING ("publicId") WHERE a.id = $1', [hash]
))[0];
const snapshot = async () => [await events(), await status(), await registry(), await aliases(), await changes(), await review()];
async function expectRejected(fn, problem) {
  const before = await snapshot();
  await assert.rejects(fn, problem);
  assert.deepEqual(await snapshot(), before);
}
const denied = { code:'42501' };
try {
  await db.exec('CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN BYPASSRLS; CREATE ROLE outsider NOLOGIN;');
  await db.exec(await sql('001_events_v2.sql'));
  await assert.rejects(db.exec(migration), /002_refresh/);
  await db.exec('ROLLBACK');
  const first = event(1);
  const others = Array.from({ length: 9 }, (_, i) => event(i + 2));
  others[0].title = ' [CANCELLED] Cello';
  const initial = [first, ...others];
  await publish(initial);
  const historical = day(-360);
  const duplicate = [event(100, historical + 'T16:00:00Z'), event(100, historical + 'T16:00:00Z', 'alias')];
  await publish(duplicate, { start: historical, end: historical });
  await db.exec(await sql('002_refresh.sql'));
  await assert.rejects(db.exec(migration), /duplicate source numbers/);
  await db.exec('ROLLBACK');
  // Remove the synthetic conflicting row using the disposable database owner.
  await db.query('DELETE FROM public."EventsV2" WHERE id = $1', [duplicate[1].id]);
  await publish(initial);
  const original = [await events(), await status()];
  await db.exec('GRANT DELETE ON public."EventsV2" TO outsider; GRANT outsider TO anon');
  await assert.rejects(db.exec(migration), /permissions for anon/);
  await db.exec('ROLLBACK');
  await db.exec('REVOKE outsider FROM anon; REVOKE DELETE ON public."EventsV2" FROM outsider');
  const rehearsal = migration.replace(/COMMIT;\s*$/, 'ROLLBACK;');
  assert.notEqual(rehearsal, migration);
  await db.exec(rehearsal);
  assert.deepEqual([await events(), await status()], original);
  assert.equal((await rows(`SELECT to_regclass('public."EventOccurrences"') AS table_name`))[0].table_name, null);
  assert.equal((await rows(`SELECT has_function_privilege('service_role',
    'public.reconcile_events_v2(jsonb,date,date,boolean,integer)', 'EXECUTE') AS allowed`))[0].allowed, true);
  await db.exec(migration);
  assert.deepEqual([await events(), await status()], original);
  const seeded = await registry();
  assert.equal(seeded.length, 11);
  assert.equal(new Set(seeded.map(o => o.publicId)).size, 11);
  for (const row of seeded) {
    assert.equal(row.initialId, row.id);
    assert.equal(row.revision, 0);
    assert.equal(row.status, row.id === others[0].id ? 'canceled' : 'scheduled');
    assert.deepEqual(row.updatedAt, original[0].find(e => e.id === row.id).updatedAt);
    assert.deepEqual(await occurrence(row.id), row);
  }
  assert.deepEqual(await changes(), []);
  assert.deepEqual(await review(), []);
  console.log('PASS prerequisites and permission errors roll back. Backfill preserves event hashes, history and timestamps.');

  for (const role of ['anon', 'authenticated', 'service_role']) {
    assert.deepEqual(await as(role, registry), seeded);
    assert.deepEqual(await as(role, aliases), await aliases());
    for (const table of ['"EventOccurrences"', '"EventAliases"']) {
      for (const query of [
        'INSERT INTO public.' + table + ' DEFAULT VALUES', 'UPDATE public.' + table + ' SET id = id',
        'DELETE FROM public.' + table, 'TRUNCATE public.' + table,
      ]) await assert.rejects(as(role, () => db.exec(query)), denied);
    }
    for (const read of [review, changes]) await assert.rejects(as(role, read), denied);
    await assert.rejects(as(role, () => db.exec('SELECT juilcal_internal.reconcile_events_v2(null,null,null,null,null)')), denied);
    if (role !== 'service_role') await expectRejected(() => publish(initial, {role}), denied);
  }
  await assert.rejects(as('outsider', registry), denied);
  await assert.rejects(as('outsider', aliases), denied);
  const policies = await rows("SELECT relrowsecurity FROM pg_class WHERE relname IN ('EventOccurrences','EventAliases')");
  assert.deepEqual(policies, [{relrowsecurity: true}, {relrowsecurity: true}]);
  console.log('PASS read-only public registry, owner-only audit and service-only RPC.');

  const before = await occurrence(first.id);
  const renamed = event(1, undefined, 'cello-sonatas');
  const ack = await publish([renamed, ...others]);
  assert.deepEqual(ack, { table:'EventsV2', upserted:10, changed:1, removed:1, replaced:1, disappeared:0, lastSuccessAt:ack.lastSuccessAt });
  assert.equal(typeof ack.lastSuccessAt, 'string');
  assert.equal((await occurrence(first.id)).publicId, before.publicId);
  assert.equal((await occurrence(first.id)).revision, 1);
  assert.equal((await occurrence(first.id)).previousStartDate, null);
  const moved = event(1, day(1) + 'T20:30:00Z', 'cello-sonatas');
  await publish([moved, ...others]);
  const current = await occurrence(moved.id);
  assert.equal(current.revision, 2);
  assert.equal(current.initialId, first.id);
  assert.equal(current.status, 'rescheduled');
  assert.equal(current.publicId, before.publicId);
  assert.deepEqual(current.previousStartDate, new Date(first.dateTime));
  for (const id of [first.id, renamed.id]) assert.deepEqual(await occurrence(id), current);
  const history = await changes();
  assert.equal(history.length, 2);
  assert.equal(history[1].before_row.id, renamed.id);
  assert.equal(history[1].after_row.id, moved.id);
  assert.equal((await publish([moved, ...others])).changed, 0);
  assert.deepEqual(await changes(), history);
  assert.deepEqual(await occurrence(first.id), current);

  const canceled = { ...moved, title: 'CANCELED: Cello', venue:'Morse Hall' };
  await publish([canceled, ...others]);
  assert.equal((await occurrence(first.id)).status, 'canceled');
  assert.equal((await occurrence(first.id)).revision, 3);
  assert.deepEqual((await occurrence(first.id)).dateTime, current.dateTime);
  await publish([first, ...others]);
  const restored = await occurrence(first.id);
  assert.equal(restored.publicId, before.publicId);
  assert.equal(restored.revision, 4);
  assert.deepEqual(restored.previousStartDate, current.dateTime);
  assert.deepEqual(await occurrence(moved.id), restored);
  console.log('PASS one permanent ID across slug edits, moves, no-op replay, cancellation and return to an old hash.');

  await expectRejected(() => publish(initial, { complete:false }), /bounded calendar/);
  await expectRejected(() => publish(initial.slice(2)), /10 percent/);
  await expectRejected(() => publish([{ ...first, id: 'a'.repeat(64) }, ...others]), /Invalid event identity/);
  await publish(others);
  const missing = await occurrence(first.id);
  assert.equal(missing.status, 'unconfirmed');
  assert.equal(missing.revision, 5);
  assert.equal(missing.title, first.title);
  await publish(others);
  assert.deepEqual(await occurrence(first.id), missing);
  await publish(initial);
  assert.equal((await occurrence(first.id)).revision, 6);
  assert.equal((await occurrence(first.id)).publicId, before.publicId);
  assert.equal((await registry()).length, seeded.length);
  console.log('PASS completeness and deletion limits, last known details and restoration without a duplicate.');

  const sibling = event(1, today + 'T20:00:00Z');
  await publish([...initial, sibling]);
  const siblingRecord = await occurrence(sibling.id);
  assert.notEqual(siblingRecord.publicId, before.publicId);
  await expectRejected(() => publish([moved, ...others, sibling]), /Ambiguous/);
  await publish(initial);
  assert.equal((await occurrence(sibling.id)).status, 'unconfirmed');
  await expectRejected(() => publish([moved, ...others]), /Ambiguous/);
  await publish([...initial, sibling]);
  assert.equal((await occurrence(sibling.id)).publicId, siblingRecord.publicId);
  const outside = event(1, day(90) + 'T21:00:00Z');
  await publish([outside], {start: day(90), end: day(91)});
  const outsideRecord = await occurrence(outside.id);
  assert.notEqual(outsideRecord.publicId, before.publicId);
  assert.equal((await review())[0].public_id, outsideRecord.publicId);
  await publish([...initial, sibling]);
  assert.deepEqual(await occurrence(outside.id), outsideRecord);
  console.log('PASS repeated shows, missing siblings and cross-window review do not steal another ID.');

  await db.exec(`
    CREATE FUNCTION fail_audit() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'Forced audit failure'; END; $$;
    CREATE TRIGGER fail_audit BEFORE INSERT ON juilcal_internal.occurrence_changes
      FOR EACH ROW EXECUTE FUNCTION fail_audit();
  `);
  await expectRejected(() => publish([renamed, ...others, sibling]), /Forced audit failure/);
  await db.exec('DROP TRIGGER fail_audit ON juilcal_internal.occurrence_changes; DROP FUNCTION fail_audit()');
  console.log('PASS failures inside 003 also undo 002 writes, aliases, timestamps and refresh acknowledgements.');

  const dst = {start:'2019-11-03', end:'2019-11-03'};
  const early = event(200, '2019-11-03T05:30:00Z');
  const late = event(200, '2019-11-03T06:30:00Z');
  await publish([early, late], dst);
  assert.notEqual((await occurrence(early.id)).publicId, (await occurrence(late.id)).publicId);
  await expectRejected(() => publish([early, late, event(201,'2019-11-04T05:00:00Z')], dst), /Invalid event/);
  assert.deepEqual(await occurrence(duplicate[0].id), seeded.find(r => r.id === duplicate[0].id));
  console.log('PASS repeated local DST times retain separate UTC instants, historical calendar unaffected.');
} finally {
  await db.close();
}
