/**
 * Offline PostgreSQL integration checks for migrations/001_events_v2.sql.
 * No credentials, network database, or repository dependencies are used.
 *
 * Install the isolated test runtime and run:
 *   npm install --prefix /tmp/juilcal-pglite-validation --no-audit --no-fund @electric-sql/pglite
 *   node tests/test_migration.mjs /tmp/juilcal-pglite-validation/node_modules/@electric-sql/pglite/dist/index.js
 */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

if (!process.argv[2]) {
  throw new Error('Pass the absolute path to an isolated @electric-sql/pglite/dist/index.js runtime.');
}
const { PGlite } = await import(pathToFileURL(resolve(process.argv[2])).href);
const db = new PGlite();
const sql = await readFile(new URL('../migrations/001_events_v2.sql', import.meta.url), 'utf8');
let checks = 0;
const check = (description) => { checks += 1; console.log(`PASS ${description}`); };
const identity = (event) => createHash('sha256').update(`${event.link}\n${event.dateTime.replace(/Z$/, '+00:00')}`).digest('hex');
const event = (number, overrides = {}) => {
  const row = {
    title: `Fixture event ${number}`, dateTime: '2026-09-20T23:30:00Z',
    venue: 'Fixture Hall', link: `https://www.juilliard.edu/event/${number}/fixture-event`,
    tags: 'Music', dayOfWeek: 'Sunday', ...overrides,
  };
  return { id: identity(row), ...row };
};
const asRole = async (role, operation) => {
  // Role names are fixed test constants, never user input.
  await db.exec(`SET ROLE ${role}`);
  try { return await operation(); } finally { await db.exec('RESET ROLE'); }
};
const publish = (events, {role = 'service_role', start = '2026-09-20', end = '2026-09-20', complete = true, pages = 1} = {}) =>
  asRole(role, () => db.query(
    'SELECT public.reconcile_events_v2($1::jsonb, $2::date, $3::date, $4::boolean, $5::integer) AS result',
    [JSON.stringify(events), start, end, complete, pages],
  ));
const snapshot = async () => (await db.query('SELECT * FROM public."EventsV2" ORDER BY id')).rows;
const expectRejectionUnchanged = async (description, operation, code) => {
  const before = await snapshot();
  await assert.rejects(operation, (error) => !code || error.code === code);
  assert.deepEqual(await snapshot(), before, `${description}: persisted rows changed`);
  check(description);
};
const legacySnapshot = async () => ({
  data: (await db.query('SELECT * FROM public."Events"')).rows,
  columns: (await db.query("SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'Events' ORDER BY ordinal_position")).rows,
  grants: (await db.query("SELECT grantee, privilege_type FROM information_schema.role_table_grants WHERE table_schema = 'public' AND table_name = 'Events' ORDER BY grantee, privilege_type")).rows,
});

try {
  await db.exec(`
    CREATE ROLE anon NOLOGIN;
    CREATE ROLE authenticated NOLOGIN;
    CREATE ROLE service_role NOLOGIN BYPASSRLS;
    CREATE ROLE unprivileged NOLOGIN;
    CREATE TABLE public."Events" (id integer PRIMARY KEY, title text NOT NULL);
    INSERT INTO public."Events" VALUES (42, 'Legacy sentinel: must remain untouched');
    GRANT SELECT ON public."Events" TO anon;
  `);
  const legacyBefore = await legacySnapshot();
  await db.exec(sql);
  check('migration applies successfully to isolated PostgreSQL');
  assert.deepEqual(await legacySnapshot(), legacyBefore);
  check('migration leaves legacy table data, columns, and privileges unchanged');

  const events = Array.from({length: 10}, (_, index) => event(index + 1));
  const initial = await publish(events);
  assert.deepEqual(initial.rows[0].result, {table: 'EventsV2', upserted: 10, removed: 0});
  assert.equal((await snapshot()).length, 10);
  check('service role can publish ten valid events through the RPC');

  for (const role of ['anon', 'authenticated', 'service_role']) {
    const selected = await asRole(role, () => db.query('SELECT id FROM public."EventsV2"'));
    assert.equal(selected.rows.length, 10);
    check(`${role} can read published events`);
  }
  for (const role of ['anon', 'authenticated', 'unprivileged']) {
    await expectRejectionUnchanged(`${role} cannot execute the publish RPC`, () => publish(events, {role}), '42501');
  }
  for (const role of ['anon', 'authenticated', 'service_role']) {
    for (const [action, statement] of [
      ['INSERT', 'INSERT INTO public."EventsV2" SELECT * FROM public."EventsV2" LIMIT 1'],
      ['UPDATE', 'UPDATE public."EventsV2" SET title = \'Unauthorized write\''],
      ['DELETE', 'DELETE FROM public."EventsV2"'],
    ]) {
      await expectRejectionUnchanged(`${role} cannot directly ${action} events`, () => asRole(role, () => db.exec(statement)), '42501');
    }
  }

  const changed = events.map((row) => ({...row, title: `${row.title} updated`}));
  const bad = (row) => [...changed.slice(0, 9), row];
  for (const [description, row] of [
    ['invalid calendar date', event(10, {dateTime: '2026-02-30T23:30:00Z'})],
    ['out-of-window date', event(10, {dateTime: '2026-09-21T23:30:00Z', dayOfWeek: 'Monday'})],
    ['incorrect weekday', event(10, {dayOfWeek: 'Monday'})],
    ['external source URL', event(10, {link: 'https://example.com/event/10/fixture-event'})],
    ['source URL containing query parameters', event(10, {link: 'https://www.juilliard.edu/event/10/fixture-event?tracking=1'})],
    ['malformed event ID', {...event(10), id: 'invalid'}],
    ['well-formed but incorrect event ID', {...event(10), id: 'a'.repeat(64)}],
    ['null event title', {...event(10), title: null}],
    ['missing event venue', (({venue, ...rest}) => rest)(event(10))],
  ]) {
    await expectRejectionUnchanged(`${description} rejects the entire batch without changing existing rows`, () => publish(bad(row)));
  }
  await expectRejectionUnchanged('duplicate event IDs reject the entire batch', () => publish([...changed, changed[0]]));
  await expectRejectionUnchanged('empty batches are refused', () => publish([]));
  await expectRejectionUnchanged('incomplete batches are refused', () => publish(changed, {complete: false}));
  await expectRejectionUnchanged('zero page counts are refused', () => publish(changed, {pages: 0}));
  await expectRejectionUnchanged('unbounded date windows are refused', () => publish(changed, {end: '2030-09-20'}));
  await expectRejectionUnchanged('removal of 20 percent of existing events is refused', () => publish(changed.slice(0, 8)));

  // Inject a failure after the UPSERT, during DELETE, to verify actual rollback.
  await db.exec(`
    CREATE FUNCTION public.reject_test_delete() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'Deliberate integration-test delete failure'; END;
    $$;
    CREATE TRIGGER test_delete_failure BEFORE DELETE ON public."EventsV2"
      FOR EACH ROW EXECUTE FUNCTION public.reject_test_delete();
  `);
  await expectRejectionUnchanged('a DELETE failure rolls back earlier UPSERT changes in the same RPC', () => publish(changed.slice(0, 9)));
  await db.exec('DROP TRIGGER test_delete_failure ON public."EventsV2"; DROP FUNCTION public.reject_test_delete();');

  const reconciled = await publish(changed.slice(0, 9));
  assert.deepEqual(reconciled.rows[0].result, {table: 'EventsV2', upserted: 9, removed: 1});
  assert.equal((await snapshot()).length, 9);
  assert.ok((await snapshot()).every((row) => row.title.endsWith(' updated')));
  check('exactly 10 percent removal succeeds and updates existing events');

  await publish([event(100, {dateTime: '2026-09-21T23:30:00Z', dayOfWeek: 'Monday'})], {start: '2026-09-21', end: '2026-09-21'});
  assert.equal((await snapshot()).length, 10);
  await publish(changed.slice(0, 9));
  assert.equal((await snapshot()).length, 10);
  check('reconciliation preserves events outside the requested date window');
  assert.deepEqual(await legacySnapshot(), legacyBefore);
  check('all migration and RPC activity leaves legacy Events unchanged');
  console.log(`\n${checks} integration checks passed using isolated PGlite; no production database accessed.`);
} finally {
  await db.close();
}
