-- Jaspersoft Studio (pgjdbc 42.7.x), statements recorded complete in the gateway log
-- (`SQL [P]` lines, infra-core-1, 2026-09-30; literals masked as '?' in the log, restored
-- from the pgjdbc source). Its DatabaseMetaData calls (getSchemas, getTables, getColumns,
-- getPrimaryKeys, getImportedKeys) match pgjdbc 42.7.8 and are in pgjdbc-42.7.8.sql.

-- @name select current_catalog
-- @source gateway log 2026-09-30, verbatim
-- @listing
select current_catalog
-- @end

-- @name select current_schema()
-- @source gateway log 2026-09-30, verbatim
-- @listing
select current_schema()
-- @end

-- @name getMaxIndexKeys()
-- @source gateway log 2026-09-30 (literal from pgjdbc getMaxIndexKeys)
-- @listing
SELECT setting FROM pg_catalog.pg_settings WHERE name='max_index_keys'
-- @end
