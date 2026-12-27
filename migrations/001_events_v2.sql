-- Reviewed local migration. Apply manually with a database owner after review.
-- Does not read, rewrite, delete from, or grant access to legacy public."Events".
BEGIN;

CREATE TABLE public."EventsV2" (
    id text PRIMARY KEY CHECK (id ~ '^[a-f0-9]{64}$'),
    title text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 2000),
    "dateTime" timestamptz NOT NULL,
    venue text NOT NULL DEFAULT '',
    link text NOT NULL CHECK (link ~ '^https://www[.]juilliard[.]edu/event/[0-9]+/[^[:space:]?#]+$'),
    tags text NOT NULL DEFAULT '',
    "dayOfWeek" text NOT NULL CHECK ("dayOfWeek" IN ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')),
    "updatedAt" timestamptz NOT NULL DEFAULT now(),
    UNIQUE (link, "dateTime")
);
CREATE INDEX "EventsV2_dateTime_idx" ON public."EventsV2" ("dateTime", id);
ALTER TABLE public."EventsV2" ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public."EventsV2" FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public."EventsV2" TO anon, authenticated, service_role;
CREATE POLICY events_v2_public_read ON public."EventsV2"
    FOR SELECT TO anon, authenticated USING (true);

-- A function call is one transaction: every validation and both mutations either
-- succeed together or roll back. No caller can supply SQL or choose a table.
CREATE FUNCTION public.reconcile_events_v2(
    p_events jsonb,
    p_start_date date,
    p_end_date date,
    p_complete boolean,
    p_page_count integer
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    batch_count integer;
    existing_count integer;
    removed_count integer;
    window_start timestamptz;
    window_end timestamptz;
BEGIN
    IF p_complete IS DISTINCT FROM true OR p_page_count IS NULL OR p_page_count NOT BETWEEN 1 AND 500
       OR p_start_date IS NULL OR p_end_date IS NULL OR p_start_date > p_end_date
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
               GROUP BY e.link, e."dateTime" HAVING count(*) > 1) THEN
        RAISE EXCEPTION 'Duplicate event occurrences in the batch';
    END IF;
    -- Serialize all calendar writers, including overlapping date windows.
    PERFORM pg_advisory_xact_lock(7420192602::bigint);
    SELECT count(*) INTO existing_count FROM public."EventsV2"
        WHERE "dateTime" >= window_start AND "dateTime" < window_end;
    SELECT count(*) INTO removed_count FROM public."EventsV2" old
        WHERE old."dateTime" >= window_start AND old."dateTime" < window_end
          AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p_events) item WHERE item->>'id' = old.id);
    IF existing_count > 0 AND removed_count::numeric / existing_count > 0.10 THEN
        RAISE EXCEPTION 'Refusing to remove more than 10 percent of an existing window; review source completeness first';
    END IF;
    INSERT INTO public."EventsV2" (id, title, "dateTime", venue, link, tags, "dayOfWeek")
        SELECT e.id, e.title, e."dateTime", e.venue, e.link, e.tags, e."dayOfWeek"
        FROM jsonb_to_recordset(p_events)
          AS e(id text, title text, "dateTime" timestamptz, venue text, link text, tags text, "dayOfWeek" text)
        ON CONFLICT (id) DO UPDATE SET
          title = EXCLUDED.title, "dateTime" = EXCLUDED."dateTime", venue = EXCLUDED.venue,
          link = EXCLUDED.link, tags = EXCLUDED.tags, "dayOfWeek" = EXCLUDED."dayOfWeek", "updatedAt" = now();
    DELETE FROM public."EventsV2" old
        WHERE old."dateTime" >= window_start AND old."dateTime" < window_end
          AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(p_events) item WHERE item->>'id' = old.id);
    RETURN jsonb_build_object('table', 'EventsV2', 'upserted', batch_count, 'removed', removed_count);
END;
$$;
REVOKE ALL ON FUNCTION public.reconcile_events_v2(jsonb, date, date, boolean, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reconcile_events_v2(jsonb, date, date, boolean, integer) TO service_role;

COMMIT;
