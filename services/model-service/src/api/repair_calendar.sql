-- Bug-9645: reconcile the canonical Modely calendar from the current fixture.
--
-- The fact table is the authority for the required date range. This operation
-- is additive and idempotent: it creates the missing calendar relation and
-- inserts missing dates, but never rewrites or deletes fact/calendar rows.
DO $repair$
DECLARE
    relation_kind "char";
    actual_columns TEXT[];
    expected_columns CONSTANT TEXT[] := ARRAY[
        'date_key:date:NO',
        'year:integer:NO',
        'quarter:integer:NO',
        'month:integer:NO',
        'day:integer:NO',
        'year_no:integer:NO',
        'half_no:integer:NO',
        'quarter_no:integer:NO',
        'month_no:integer:NO',
        'week_no:integer:NO',
        'day_no:integer:NO',
        'iso_year:integer:NO'
    ];
    primary_key_columns TEXT[];
    first_fact_date DATE;
    last_fact_date DATE;
    missing_date_count BIGINT;
    semantic_mismatch_count BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended('tessallite:hosted-modely:calendar-repair', 0)
    );

    IF to_regnamespace('demo_data') IS NULL THEN
        RAISE EXCEPTION 'required schema demo_data does not exist';
    END IF;
    IF to_regclass('demo_data.payment_transaction') IS NULL THEN
        RAISE EXCEPTION 'required fact relation demo_data.payment_transaction does not exist';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'demo_data'
          AND table_name = 'payment_transaction'
          AND column_name = 'business_date'
          AND data_type = 'date'
    ) THEN
        RAISE EXCEPTION
            'demo_data.payment_transaction.business_date must exist with type date';
    END IF;

    SELECT min(business_date), max(business_date)
    INTO first_fact_date, last_fact_date
    FROM demo_data.payment_transaction;

    IF first_fact_date IS NULL OR last_fact_date IS NULL THEN
        RAISE EXCEPTION
            'cannot build demo_data.calendar from an empty or undated fixture';
    END IF;
    IF first_fact_date > last_fact_date THEN
        RAISE EXCEPTION
            'invalid fixture date range: % is after %',
            first_fact_date,
            last_fact_date;
    END IF;

    IF to_regclass('demo_data.calendar') IS NULL THEN
        CREATE TABLE demo_data.calendar (
            date_key DATE PRIMARY KEY,
            year INTEGER NOT NULL,
            quarter INTEGER NOT NULL,
            month INTEGER NOT NULL,
            day INTEGER NOT NULL,
            year_no INTEGER NOT NULL,
            half_no INTEGER NOT NULL,
            quarter_no INTEGER NOT NULL,
            month_no INTEGER NOT NULL,
            week_no INTEGER NOT NULL,
            day_no INTEGER NOT NULL
        );
    ELSE
        SELECT c.relkind
        INTO relation_kind
        FROM pg_catalog.pg_class AS c
        WHERE c.oid = to_regclass('demo_data.calendar');

        IF relation_kind <> 'r' THEN
            RAISE EXCEPTION
                'demo_data.calendar must be an ordinary table, found relkind %',
                relation_kind;
        END IF;
    END IF;

    -- Keep Gregorian year labels for months and quarters. Group week_no by iso_year.
    ALTER TABLE demo_data.calendar ADD COLUMN IF NOT EXISTS iso_year INTEGER
        GENERATED ALWAYS AS (EXTRACT(ISOYEAR FROM date_key)) STORED NOT NULL;

    SELECT array_agg(
        format('%s:%s:%s', column_name, data_type, is_nullable)
        ORDER BY ordinal_position
    )
    INTO actual_columns
    FROM information_schema.columns
    WHERE table_schema = 'demo_data'
      AND table_name = 'calendar';

    IF actual_columns IS DISTINCT FROM expected_columns THEN
        RAISE EXCEPTION
            'demo_data.calendar column shape mismatch: expected %, found %',
            expected_columns,
            actual_columns;
    END IF;

    SELECT array_agg(attribute.attname ORDER BY key_column.ordinality)
    INTO primary_key_columns
    FROM pg_catalog.pg_constraint AS constraint_row
    CROSS JOIN LATERAL unnest(constraint_row.conkey)
        WITH ORDINALITY AS key_column(attnum, ordinality)
    JOIN pg_catalog.pg_attribute AS attribute
      ON attribute.attrelid = constraint_row.conrelid
     AND attribute.attnum = key_column.attnum
    WHERE constraint_row.conrelid = to_regclass('demo_data.calendar')
      AND constraint_row.contype = 'p';

    IF primary_key_columns IS DISTINCT FROM ARRAY['date_key']::TEXT[] THEN
        RAISE EXCEPTION
            'demo_data.calendar primary key mismatch: expected {date_key}, found %',
            primary_key_columns;
    END IF;

    INSERT INTO demo_data.calendar (
        date_key,
        year,
        quarter,
        month,
        day,
        year_no,
        half_no,
        quarter_no,
        month_no,
        week_no,
        day_no
    )
    SELECT
        generated_date::DATE,
        EXTRACT(YEAR FROM generated_date)::INTEGER,
        EXTRACT(QUARTER FROM generated_date)::INTEGER,
        EXTRACT(MONTH FROM generated_date)::INTEGER,
        EXTRACT(DAY FROM generated_date)::INTEGER,
        EXTRACT(YEAR FROM generated_date)::INTEGER,
        CASE
            WHEN EXTRACT(MONTH FROM generated_date)::INTEGER <= 6 THEN 1
            ELSE 2
        END,
        EXTRACT(QUARTER FROM generated_date)::INTEGER,
        EXTRACT(MONTH FROM generated_date)::INTEGER,
        EXTRACT(WEEK FROM generated_date)::INTEGER,
        EXTRACT(DAY FROM generated_date)::INTEGER
    FROM generate_series(
        first_fact_date,
        last_fact_date,
        INTERVAL '1 day'
    ) AS generated_series(generated_date)
    ON CONFLICT (date_key) DO NOTHING;

    SELECT count(*)
    INTO missing_date_count
    FROM generate_series(
        first_fact_date,
        last_fact_date,
        INTERVAL '1 day'
    ) AS required_date(date_key)
    LEFT JOIN demo_data.calendar AS calendar_row
      ON calendar_row.date_key = required_date.date_key::DATE
    WHERE calendar_row.date_key IS NULL;

    IF missing_date_count <> 0 THEN
        RAISE EXCEPTION
            'demo_data.calendar is missing % date(s) from fact range % through %',
            missing_date_count,
            first_fact_date,
            last_fact_date;
    END IF;

    SELECT count(*)
    INTO semantic_mismatch_count
    FROM demo_data.calendar AS calendar_row
    WHERE calendar_row.date_key BETWEEN first_fact_date AND last_fact_date
      AND (
           calendar_row.year <> EXTRACT(YEAR FROM calendar_row.date_key)::INTEGER
        OR calendar_row.quarter <> EXTRACT(QUARTER FROM calendar_row.date_key)::INTEGER
        OR calendar_row.month <> EXTRACT(MONTH FROM calendar_row.date_key)::INTEGER
        OR calendar_row.day <> EXTRACT(DAY FROM calendar_row.date_key)::INTEGER
        OR calendar_row.year_no <> EXTRACT(YEAR FROM calendar_row.date_key)::INTEGER
        OR calendar_row.half_no <> CASE
             WHEN EXTRACT(MONTH FROM calendar_row.date_key)::INTEGER <= 6 THEN 1
             ELSE 2
           END
        OR calendar_row.quarter_no <> EXTRACT(QUARTER FROM calendar_row.date_key)::INTEGER
        OR calendar_row.month_no <> EXTRACT(MONTH FROM calendar_row.date_key)::INTEGER
        OR calendar_row.iso_year <> EXTRACT(ISOYEAR FROM calendar_row.date_key)::INTEGER
        OR calendar_row.week_no <> EXTRACT(WEEK FROM calendar_row.date_key)::INTEGER
        OR calendar_row.day_no <> EXTRACT(DAY FROM calendar_row.date_key)::INTEGER
      );

    IF semantic_mismatch_count <> 0 THEN
        RAISE EXCEPTION
            'demo_data.calendar contains % non-canonical row(s) in fact range',
            semantic_mismatch_count;
    END IF;
END
$repair$;
