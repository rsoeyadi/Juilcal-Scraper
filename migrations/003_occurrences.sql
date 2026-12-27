-- Apply once as the owner after 002. The 002 writer remains the validator.
-- The registry mirrors the previous successful batch until that writer has
-- returned. Both steps execute under its lock, in the same transaction.
BEGIN;
SELECT pg_catalog.pg_advisory_xact_lock(7420192602::bigint);

DO $$
BEGIN
    IF pg_catalog.to_regclass('public."CalendarRefresh"') IS NULL OR
       pg_catalog.to_regprocedure('public.reconcile_events_v2(jsonb,date,date,boolean,integer)') IS NULL THEN
        RAISE EXCEPTION 'Apply 002_refresh.sql first';
    END IF;
    IF EXISTS (SELECT 1 FROM public."EventsV2"
               GROUP BY split_part(link, '/', 5), "dateTime" HAVING count(*) > 1) THEN
        RAISE EXCEPTION 'Review duplicate source numbers and start times before backfill';
    END IF;
END;
$$;

CREATE SCHEMA juilcal_internal;
REVOKE ALL ON SCHEMA juilcal_internal FROM PUBLIC, anon, authenticated, service_role;

-- Only published calendar information belongs in the two public tables.
-- id is always the last confirmed EventsV2 hash. initialId never changes.
CREATE TABLE public."EventOccurrences" (
    "publicId" uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    "sourceNumber" text NOT NULL CHECK ("sourceNumber" ~ '^[0-9]+$'),
    "initialId" text NOT NULL UNIQUE CHECK ("initialId" ~ '^[a-f0-9]{64}$'),
    id text NOT NULL UNIQUE CHECK (id ~ '^[a-f0-9]{64}$'),
    title text NOT NULL,
    "dateTime" timestamptz NOT NULL,
    "previousStartDate" timestamptz,
    venue text NOT NULL,
    link text NOT NULL CHECK (split_part(link, '/', 5) = "sourceNumber"),
    tags text NOT NULL,
    "dayOfWeek" text NOT NULL,
    status text NOT NULL CHECK (status IN ('scheduled', 'rescheduled', 'canceled', 'unconfirmed')),
    revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
    "updatedAt" timestamptz NOT NULL,
    UNIQUE ("sourceNumber", "dateTime")
);
CREATE INDEX occurrence_schedule ON public."EventOccurrences" ("dateTime", id);

CREATE TABLE public."EventAliases" (
    id text PRIMARY KEY CHECK (id ~ '^[a-f0-9]{64}$'),
    "publicId" uuid NOT NULL REFERENCES public."EventOccurrences" ("publicId")
);
CREATE INDEX aliases_by_occurrence ON public."EventAliases" ("publicId");

ALTER TABLE public."EventOccurrences" ENABLE ROW LEVEL SECURITY;
ALTER TABLE public."EventAliases" ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public."EventOccurrences", public."EventAliases"
    FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public."EventOccurrences", public."EventAliases"
    TO anon, authenticated, service_role;
CREATE POLICY occurrences_public_read ON public."EventOccurrences"
    FOR SELECT TO anon, authenticated USING (true);
CREATE POLICY aliases_public_read ON public."EventAliases"
    FOR SELECT TO anon, authenticated USING (true);

CREATE FUNCTION juilcal_internal.canceled(title text) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
    SELECT title ~* '^\s*(cancell?ed\s*([:–—-]|$)|\[cancell?ed\])';
$$;
REVOKE ALL ON FUNCTION juilcal_internal.canceled(text) FROM PUBLIC, anon, authenticated, service_role;

INSERT INTO public."EventOccurrences"
    ("sourceNumber", "initialId", id, title, "dateTime", venue, link, tags, "dayOfWeek", status, "updatedAt")
SELECT split_part(link, '/', 5), id, id, title, "dateTime", venue, link, tags, "dayOfWeek",
       CASE WHEN juilcal_internal.canceled(title) THEN 'canceled' ELSE 'scheduled' END, "updatedAt"
FROM public."EventsV2";
INSERT INTO public."EventAliases" (id, "publicId") SELECT id, "publicId" FROM public."EventOccurrences";

-- A durable audit trail for a future opt-in notification worker. No subscriber
-- data is stored here. An unconfirmed listing is never a cancellation.
CREATE TABLE juilcal_internal.occurrence_changes (
    public_id uuid NOT NULL REFERENCES public."EventOccurrences" ("publicId"),
    revision integer NOT NULL,
    changed_at timestamptz NOT NULL,
    before_row jsonb NOT NULL,
    after_row jsonb NOT NULL,
    PRIMARY KEY (public_id, revision)
);
-- A newly observed show with an existing number outside this run could be
-- another performance or a move across the boundary. Never move it silently.
CREATE TABLE juilcal_internal.occurrence_review (
    public_id uuid PRIMARY KEY REFERENCES public."EventOccurrences" ("publicId"),
    reason text NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE juilcal_internal.occurrence_changes ENABLE ROW LEVEL SECURITY;
ALTER TABLE juilcal_internal.occurrence_review ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE juilcal_internal.occurrence_changes, juilcal_internal.occurrence_review
    FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION juilcal_internal.record_occurrence() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    INSERT INTO public."EventAliases" (id, "publicId") VALUES (NEW.id, NEW."publicId")
        ON CONFLICT (id) DO NOTHING;
    IF NOT EXISTS (SELECT 1 FROM public."EventAliases" a WHERE a.id = NEW.id AND a."publicId" = NEW."publicId") THEN
        RAISE EXCEPTION 'Review conflicting ownership of a previous performance hash';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        INSERT INTO juilcal_internal.occurrence_changes
            VALUES (NEW."publicId", NEW.revision, NEW."updatedAt", to_jsonb(OLD), to_jsonb(NEW));
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION juilcal_internal.record_occurrence() FROM PUBLIC, anon, authenticated, service_role;
CREATE TRIGGER track_occurrences AFTER INSERT OR UPDATE ON public."EventOccurrences"
    FOR EACH ROW EXECUTE FUNCTION juilcal_internal.record_occurrence();

-- Retain the exact 002 implementation in a non-exposed schema. A caller
-- must never be able to publish events without updating their identities.
ALTER FUNCTION public.reconcile_events_v2(jsonb,date,date,boolean,integer) SET SCHEMA juilcal_internal;
REVOKE ALL ON FUNCTION juilcal_internal.reconcile_events_v2(jsonb,date,date,boolean,integer)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.reconcile_events_v2(
    p_events jsonb, p_start_date date, p_end_date date, p_complete boolean, p_page_count integer
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog SET timezone = 'UTC' AS $$
DECLARE
    ack jsonb;
    window_start timestamptz;
    window_end timestamptz;
    entry record;
    target public."EventOccurrences"%ROWTYPE;
    next_status text;
BEGIN
    -- 002 validates the batch, acquires the transaction lock and applies the
    -- original 10%/ambiguity guards. Any later exception undoes all of this.
    ack := juilcal_internal.reconcile_events_v2(
        p_events, p_start_date, p_end_date, p_complete, p_page_count);
    window_start := p_start_date::timestamp AT TIME ZONE 'America/New_York';
    window_end := (p_end_date + 1)::timestamp AT TIME ZONE 'America/New_York';

    -- Freeze global counts and matches before assigning any new identities.
    -- Only changed rows enter the loop. An exact number + instant survives
    -- both URL edits and reappearance after a missing batch.
    FOR entry IN
        WITH current_rows AS (
            SELECT e.*, split_part(e.link, '/', 5) AS num,
                   count(*) OVER (PARTITION BY split_part(e.link, '/', 5)) AS total_now
            FROM public."EventsV2" e
        ), prior AS (
            SELECT o."sourceNumber" AS num, count(*) AS total,
                   bool_or(o."dateTime" < window_start OR o."dateTime" >= window_end) AS outside_window,
                   bool_or(o."dateTime" >= window_start AND o."dateTime" < window_end
                           AND o.status <> 'unconfirmed' AND e.id IS NULL) AS missing_active
            FROM public."EventOccurrences" o
            LEFT JOIN current_rows e ON e.num = o."sourceNumber" AND e."dateTime" = o."dateTime"
            GROUP BY o."sourceNumber"
        )
        SELECT e.*, p.total, p.outside_window, p.missing_active, o."publicId" AS exact_id, o.status AS prior_status
        FROM current_rows e LEFT JOIN prior p USING (num)
        LEFT JOIN public."EventOccurrences" o ON o."sourceNumber" = e.num AND o."dateTime" = e."dateTime"
        WHERE e."dateTime" >= window_start AND e."dateTime" < window_end
          AND (o."publicId" IS NULL OR o.status = 'unconfirmed' OR
               (o.id, o.title, o.venue, o.tags, o.link, o."dayOfWeek")
               IS DISTINCT FROM (e.id, e.title, e.venue, e.tags, e.link, e."dayOfWeek"))
    LOOP
        -- 002 handles series in the live table. Include tombstones here so
        -- a recently missing sibling cannot turn a series into a singleton.
        IF entry.missing_active AND (entry.total > 1 OR entry.total_now > 1)
           AND (entry.exact_id IS NULL OR entry.prior_status = 'unconfirmed') THEN
            RAISE EXCEPTION 'Ambiguous reschedule including unconfirmed occurrences, review number %', entry.num;
        END IF;

        IF entry.exact_id IS NOT NULL THEN
            SELECT * INTO STRICT target FROM public."EventOccurrences" WHERE "publicId" = entry.exact_id;
        ELSIF entry.total = 1 AND entry.total_now = 1 AND NOT entry.outside_window THEN
            SELECT * INTO STRICT target FROM public."EventOccurrences" WHERE "sourceNumber" = entry.num;
        ELSE
            INSERT INTO public."EventOccurrences"
                ("sourceNumber", "initialId", id, title, "dateTime", venue, link, tags, "dayOfWeek", status, "updatedAt")
            VALUES (entry.num, entry.id, entry.id, entry.title, entry."dateTime", entry.venue, entry.link,
                    entry.tags, entry."dayOfWeek",
                    CASE WHEN juilcal_internal.canceled(entry.title) THEN 'canceled' ELSE 'scheduled' END, entry."updatedAt")
            RETURNING * INTO target;
            IF entry.outside_window THEN
                INSERT INTO juilcal_internal.occurrence_review (public_id, reason)
                VALUES (target."publicId", 'Shared number outside coverage. Confirm series or cross-window move.');
            END IF;
            CONTINUE;
        END IF;

        next_status := CASE
            WHEN juilcal_internal.canceled(entry.title) THEN 'canceled'
            WHEN target."dateTime" <> entry."dateTime" OR target."previousStartDate" IS NOT NULL THEN 'rescheduled'
            ELSE 'scheduled' END;
        UPDATE public."EventOccurrences"
        SET id = entry.id, title = entry.title, venue = entry.venue, link = entry.link,
            tags = entry.tags, "dayOfWeek" = entry."dayOfWeek", status = next_status,
            "previousStartDate" = CASE WHEN target."dateTime" <> entry."dateTime"
                                       THEN target."dateTime" ELSE target."previousStartDate" END,
            "dateTime" = entry."dateTime", revision = target.revision + 1, "updatedAt" = clock_timestamp()
        WHERE "publicId" = target."publicId";
    END LOOP;

    -- Don't delete permanent links and don't infer a cancellation from absence.
    UPDATE public."EventOccurrences" o
    SET status = 'unconfirmed', revision = o.revision + 1, "updatedAt" = clock_timestamp()
    WHERE o."dateTime" >= window_start AND o."dateTime" < window_end AND o.status <> 'unconfirmed'
      AND NOT EXISTS (SELECT 1 FROM public."EventsV2" e WHERE e.id = o.id);
    RETURN ack;
END;
$$;
REVOKE ALL ON FUNCTION public.reconcile_events_v2(jsonb,date,date,boolean,integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reconcile_events_v2(jsonb,date,date,boolean,integer) TO service_role;

DO $$
DECLARE
    actor text;
    relation regclass;
BEGIN
    FOREACH actor IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        FOREACH relation IN ARRAY ARRAY['public."EventOccurrences"'::regclass, 'public."EventAliases"'::regclass,
                                        'public."EventsV2"'::regclass, 'public."CalendarRefresh"'::regclass] LOOP
            IF NOT pg_catalog.has_table_privilege(actor, relation, 'SELECT')
               OR pg_catalog.has_table_privilege(actor, relation, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') THEN
                RAISE EXCEPTION 'Unexpected permissions for % on %', actor, relation;
            END IF;
        END LOOP;
        IF pg_catalog.has_schema_privilege(actor, 'juilcal_internal', 'USAGE,CREATE')
           OR pg_catalog.has_function_privilege(actor, 'juilcal_internal.reconcile_events_v2(jsonb,date,date,boolean,integer)', 'EXECUTE')
           OR pg_catalog.has_function_privilege(actor, 'public.reconcile_events_v2(jsonb,date,date,boolean,integer)', 'EXECUTE')
               <> (actor = 'service_role') THEN
            RAISE EXCEPTION 'Unexpected reconciliation privileges for %', actor;
        END IF;
    END LOOP;
END;
$$;

NOTIFY pgrst, 'reload schema';
COMMIT;
