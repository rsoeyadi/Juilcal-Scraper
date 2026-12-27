-- Apply once as the database owner after 001_events_v2.sql. Existing event
-- rows and IDs stay intact. No refresh is inferred from historical timestamps.
BEGIN;

DO $$
BEGIN
    IF pg_catalog.to_regclass('public."EventsV2"') IS NULL OR
       pg_catalog.to_regprocedure('public.reconcile_events_v2(jsonb,date,date,boolean,integer)') IS NULL THEN
        RAISE EXCEPTION 'Apply 001_events_v2.sql first';
    END IF;
END;
$$;

-- The public calendar needs one success record, never private logs or errors.
CREATE TABLE public."CalendarRefresh" (
    id smallint PRIMARY KEY CHECK (id = 1),
    "lastSuccessAt" timestamptz NOT NULL,
    "lastFullSuccessAt" timestamptz,
    "startDate" date NOT NULL,
    "endDate" date NOT NULL CHECK ("endDate" - "startDate" BETWEEN 0 AND 731),
    "eventCount" integer NOT NULL CHECK ("eventCount" BETWEEN 1 AND 20000),
    "pageCount" integer NOT NULL CHECK ("pageCount" BETWEEN 1 AND 500)
);
ALTER TABLE public."CalendarRefresh" ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public."CalendarRefresh" FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public."CalendarRefresh" TO anon, authenticated, service_role;
CREATE POLICY calendar_refresh_public_read ON public."CalendarRefresh"
    FOR SELECT TO anon, authenticated USING (true);

CREATE OR REPLACE FUNCTION public.reconcile_events_v2(
    p_events jsonb,
    p_start_date date,
    p_end_date date,
    p_complete boolean,
    p_page_count integer
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
SET timezone = 'UTC'
AS $$
DECLARE
    batch_count integer;
    existing_count integer;
    changed_count integer;
    removed_count integer;
    disappeared_count integer;
    ambiguous boolean;
    window_start timestamptz;
    window_end timestamptz;
    success_at timestamptz;
    today_ny date;
BEGIN
    IF p_complete IS DISTINCT FROM true OR p_page_count IS NULL OR p_page_count NOT BETWEEN 1 AND 500
       OR p_start_date IS NULL OR p_end_date IS NULL OR p_start_date > p_end_date
       OR NOT isfinite(p_start_date) OR NOT isfinite(p_end_date)
       OR p_end_date - p_start_date > 731 THEN
        RAISE EXCEPTION 'A complete, bounded calendar window is required';
    END IF;
    IF p_events IS NULL OR jsonb_typeof(p_events) <> 'array' THEN
        RAISE EXCEPTION 'Events must be an array';
    END IF;
    batch_count := jsonb_array_length(p_events);
    IF batch_count NOT BETWEEN 1 AND 20000 THEN
        RAISE EXCEPTION 'Refusing an empty or oversized calendar batch';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_events) item
               WHERE jsonb_typeof(item) <> 'object'
                  OR NOT (item ?& ARRAY['id', 'title', 'dateTime', 'venue', 'link', 'tags', 'dayOfWeek'])
                  OR item->>'dateTime' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
                  OR EXISTS (SELECT 1 FROM jsonb_each(item) entry WHERE jsonb_typeof(entry.value) <> 'string')) THEN
        RAISE EXCEPTION 'Every event requires non-null string fields';
    END IF;
    window_start := p_start_date::timestamp AT TIME ZONE 'America/New_York';
    window_end := (p_end_date + 1)::timestamp AT TIME ZONE 'America/New_York';
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_events)
          AS e(id text, title text, "dateTime" timestamptz, venue text, link text, tags text, "dayOfWeek" text)
        WHERE e.id !~ '^[a-f0-9]{64}$' OR length(btrim(e.title)) NOT BETWEEN 1 AND 2000
          OR e."dateTime" < window_start OR e."dateTime" >= window_end
          OR NOT isfinite(e."dateTime")
          OR e.link !~ '^https://www[.]juilliard[.]edu/event/[0-9]+/[^[:space:]?#]+$'
          OR e."dayOfWeek" <> (ARRAY['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'])
             [1 + extract(dow FROM e."dateTime" AT TIME ZONE 'America/New_York')::integer]
          OR length(e.venue) > 2000 OR length(e.tags) > 10000
          OR e.id <> encode(sha256(convert_to(e.link || E'\n' ||
             to_char(e."dateTime" AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'), 'UTF8')), 'hex')
    ) THEN
        RAISE EXCEPTION 'Invalid event identity, source URL, title, date, or weekday';
    END IF;
    IF (SELECT count(DISTINCT item->>'id') FROM jsonb_array_elements(p_events) item) <> batch_count THEN
        RAISE EXCEPTION 'Duplicate event IDs in the batch';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_to_recordset(p_events) AS e(link text, "dateTime" timestamptz)
               GROUP BY split_part(e.link, '/', 5), e."dateTime" HAVING count(*) > 1) THEN
        RAISE EXCEPTION 'Duplicate source event number and time in the batch';
    END IF;

    -- The writer lock also covers the comparison and success metadata.
    PERFORM pg_advisory_xact_lock(7420192602::bigint);
    IF EXISTS (SELECT 1 FROM public."EventsV2"
               WHERE "dateTime" >= window_start AND "dateTime" < window_end
               GROUP BY split_part(link, '/', 5), "dateTime" HAVING count(*) > 1) THEN
        RAISE EXCEPTION 'Conflicting stored occurrences in the requested window';
    END IF;

    -- First match the source number and instant. A changed slug at the same
    -- instant is the same performance, even for a series. A moved instant is
    -- safe to pair only for one old performance globally and one incoming.
    WITH prior AS (
        SELECT split_part(link, '/', 5) AS number, "dateTime" AS instant,
               "dateTime" >= window_start AND "dateTime" < window_end AS in_window
        FROM public."EventsV2"
    ), incoming AS (
        SELECT split_part(link, '/', 5) AS number, "dateTime" AS instant
        FROM jsonb_to_recordset(p_events) AS e(link text, "dateTime" timestamptz)
    ), matches AS (
        SELECT number, count(prior.instant) AS old_total, count(incoming.instant) AS new_total,
               count(*) FILTER (WHERE prior.in_window) AS old_in_window,
               count(*) FILTER (WHERE prior.in_window AND incoming.instant IS NULL) AS missing,
               count(*) FILTER (WHERE prior.instant IS NULL) AS added
        FROM prior FULL JOIN incoming USING (number, instant)
        GROUP BY number
    )
    SELECT coalesce(sum(old_in_window), 0),
           coalesce(sum(missing) FILTER (WHERE added = 0), 0),
           bool_or(missing > 0 AND added > 0 AND (old_total > 1 OR new_total > 1))
    INTO existing_count, disappeared_count, ambiguous
    FROM matches;
    IF ambiguous THEN
        RAISE EXCEPTION 'Ambiguous reschedule for a multi-performance event; review source occurrences';
    END IF;
    IF disappeared_count * 10 > existing_count THEN
        RAISE EXCEPTION 'Refusing to remove more than 10 percent of an existing window; review source completeness first';
    END IF;

    -- Preserve the validated hash for every stored row. A new URL or instant
    -- gets its own hash. Unchanged rows keep their original updatedAt.
    INSERT INTO public."EventsV2" AS old (id, title, "dateTime", venue, link, tags, "dayOfWeek")
        SELECT e.id, e.title, e."dateTime", e.venue, e.link, e.tags, e."dayOfWeek"
        FROM jsonb_to_recordset(p_events)
          AS e(id text, title text, "dateTime" timestamptz, venue text, link text, tags text, "dayOfWeek" text)
        ON CONFLICT (id) DO UPDATE SET
          title = EXCLUDED.title, venue = EXCLUDED.venue, tags = EXCLUDED.tags,
          "dayOfWeek" = EXCLUDED."dayOfWeek", "updatedAt" = clock_timestamp()
        WHERE (old.title, old.venue, old.tags, old."dayOfWeek")
           IS DISTINCT FROM (EXCLUDED.title, EXCLUDED.venue, EXCLUDED.tags, EXCLUDED."dayOfWeek");
    GET DIAGNOSTICS changed_count = ROW_COUNT;
    DELETE FROM public."EventsV2" old
        WHERE old."dateTime" >= window_start AND old."dateTime" < window_end
          AND NOT EXISTS (SELECT 1 FROM jsonb_to_recordset(p_events) AS e(id text) WHERE e.id = old.id);
    GET DIAGNOSTICS removed_count = ROW_COUNT;

    -- Short imports and backfills don't indicate that upcoming data is fresh.
    -- A full refresh covers at least 365 days, including today in New York.
    success_at := clock_timestamp();
    today_ny := (success_at AT TIME ZONE 'America/New_York')::date;
    IF p_start_date <= today_ny AND p_end_date >= today_ny + 59 THEN
        INSERT INTO public."CalendarRefresh" AS previous
            (id, "lastSuccessAt", "lastFullSuccessAt", "startDate", "endDate", "eventCount", "pageCount")
        VALUES (1, success_at, CASE WHEN p_end_date >= today_ny + 364 THEN success_at END,
                p_start_date, p_end_date, batch_count, p_page_count)
        ON CONFLICT (id) DO UPDATE SET
            "lastSuccessAt" = EXCLUDED."lastSuccessAt",
            "lastFullSuccessAt" = coalesce(EXCLUDED."lastFullSuccessAt", previous."lastFullSuccessAt"),
            "startDate" = EXCLUDED."startDate", "endDate" = EXCLUDED."endDate",
            "eventCount" = EXCLUDED."eventCount", "pageCount" = EXCLUDED."pageCount";
    ELSE
        success_at := NULL;
    END IF;
    -- Keep the original accepted count and physical deletion count. The new
    -- fields distinguish actual writes, replacements and disappeared shows.
    RETURN jsonb_build_object(
        'table', 'EventsV2', 'upserted', batch_count, 'removed', removed_count,
        'changed', changed_count, 'replaced', removed_count - disappeared_count,
        'disappeared', disappeared_count, 'lastSuccessAt', success_at
    );
END;
$$;
REVOKE ALL ON FUNCTION public.reconcile_events_v2(jsonb, date, date, boolean, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reconcile_events_v2(jsonb, date, date, boolean, integer) TO service_role;

-- Abort if inherited grants would expose either write path to a browser.
DO $$
DECLARE
    rpc regprocedure := 'public.reconcile_events_v2(jsonb,date,date,boolean,integer)'::regprocedure;
    browser text;
BEGIN
    FOREACH browser IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF pg_catalog.has_function_privilege(browser, rpc, 'EXECUTE')
           OR pg_catalog.has_table_privilege(browser, 'public."EventsV2"', 'INSERT,UPDATE,DELETE,TRUNCATE')
           OR pg_catalog.has_table_privilege(browser, 'public."CalendarRefresh"', 'INSERT,UPDATE,DELETE,TRUNCATE')
           OR NOT pg_catalog.has_table_privilege(browser, 'public."EventsV2"', 'SELECT')
           OR NOT pg_catalog.has_table_privilege(browser, 'public."CalendarRefresh"', 'SELECT') THEN
            RAISE EXCEPTION 'Unexpected calendar permissions for %', browser;
        END IF;
    END LOOP;
    IF NOT pg_catalog.has_function_privilege('service_role', rpc, 'EXECUTE') THEN
        RAISE EXCEPTION 'Missing calendar publisher permission';
    END IF;
END;
$$;

NOTIFY pgrst, 'reload schema';
COMMIT;
