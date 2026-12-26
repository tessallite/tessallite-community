-- psycopg 3.2.3 type introspection (TypeInfo.fetch and its range / multirange / composite /
-- enum subclasses), server-side binding: %(name)s is sent as $1 (PostgreSQL >= 9.4 uses to_regtype).

-- @name TypeInfo.fetch('int4')
-- @source psycopg 3.2.3 psycopg/_typeinfo.py TypeInfo._get_info_query
-- @params ["int4"]
-- @param_oids [25]
-- @listing
SELECT
    typname AS name, oid, typarray AS array_oid,
    oid::regtype::text AS regtype, typdelim AS delimiter
FROM pg_type t
WHERE t.oid = to_regtype($1)
ORDER BY t.oid
-- @end

-- @name TypeInfo.fetch('int4[]')
-- @source psycopg 3.2.3 psycopg/_typeinfo.py TypeInfo._get_info_query
-- @params ["int4[]"]
-- @param_oids [25]
-- @listing
SELECT
    typname AS name, oid, typarray AS array_oid,
    oid::regtype::text AS regtype, typdelim AS delimiter
FROM pg_type t
WHERE t.oid = to_regtype($1)
ORDER BY t.oid
-- @end

-- @name RangeInfo.fetch('int4range')
-- @source psycopg 3.2.3 psycopg/types/range.py RangeInfo._get_info_query
-- @params ["int4range"]
-- @param_oids [25]
-- @listing
SELECT t.typname AS name, t.oid AS oid, t.typarray AS array_oid,
    t.oid::regtype::text AS regtype,
    r.rngsubtype AS subtype_oid
FROM pg_type t
JOIN pg_range r ON t.oid = r.rngtypid
WHERE t.oid = to_regtype($1)
-- @end

-- @name MultirangeInfo.fetch('int4multirange')
-- @source psycopg 3.2.3 psycopg/types/multirange.py MultirangeInfo._get_info_query
-- @params ["int4multirange"]
-- @param_oids [25]
-- @listing
SELECT t.typname AS name, t.oid AS oid, t.typarray AS array_oid,
    t.oid::regtype::text AS regtype,
    r.rngtypid AS range_oid, r.rngsubtype AS subtype_oid
FROM pg_type t
JOIN pg_range r ON t.oid = r.rngmultitypid
WHERE t.oid = to_regtype($1)
-- @end

-- @name CompositeInfo.fetch('retail.sales')
-- @source psycopg 3.2.3 psycopg/types/composite.py CompositeInfo._get_info_query
-- @params ["retail.sales"]
-- @param_oids [25]
-- @listing
SELECT
    t.typname AS name, t.oid AS oid, t.typarray AS array_oid,
    t.oid::regtype::text AS regtype,
    coalesce(a.fnames, '{}') AS field_names,
    coalesce(a.ftypes, '{}') AS field_types
FROM pg_type t
LEFT JOIN (
    SELECT
        attrelid,
        array_agg(attname) AS fnames,
        array_agg(atttypid) AS ftypes
    FROM (
        SELECT a.attrelid, a.attname, a.atttypid
        FROM pg_attribute a
        JOIN pg_type t ON t.typrelid = a.attrelid
        WHERE t.oid = to_regtype($1)
        AND a.attnum > 0
        AND NOT a.attisdropped
        ORDER BY a.attnum
    ) x
    GROUP BY attrelid
) a ON a.attrelid = t.typrelid
WHERE t.oid = to_regtype($1)
-- @end

-- @name EnumInfo.fetch('int4')
-- @source psycopg 3.2.3 psycopg/types/enum.py EnumInfo._get_info_query
-- @params ["int4"]
-- @param_oids [25]
-- @listing
SELECT name, oid, array_oid, array_agg(label) AS labels
FROM (
    SELECT
        t.typname AS name, t.oid AS oid, t.typarray AS array_oid,
        e.enumlabel AS label
    FROM pg_type t
    LEFT JOIN  pg_enum e
    ON e.enumtypid = t.oid
    WHERE t.oid = to_regtype($1)
    ORDER BY e.enumsortorder
) x
GROUP BY name, oid, array_oid
-- @end
