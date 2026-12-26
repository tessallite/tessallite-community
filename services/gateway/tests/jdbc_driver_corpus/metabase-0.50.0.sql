-- Metabase v0.50.0 PostgreSQL driver (src/metabase/driver/postgres.clj): the metadata SQL
-- written as strings in the driver. Its table listing (describe-syncable-tables) is built with
-- HoneySQL at run time and table/column sync goes through pgjdbc DatabaseMetaData (see the
-- pgjdbc file); the HoneySQL text is left to live verification.

-- @name enum-types
-- @source metabase v0.50.0 src/metabase/driver/postgres.clj enum-types
-- @listing
SELECT nspname, typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE t.oid IN (SELECT DISTINCT enumtypid FROM pg_enum e)
-- @end

-- @name current-user-table-privileges
-- @source metabase v0.50.0 src/metabase/driver/postgres.clj sql-jdbc.sync/current-user-table-privileges
-- @listing
with table_privileges as (
 select
   NULL as role,
   t.schemaname as schema,
   t.objectname as table,
   pg_catalog.has_any_column_privilege(current_user, '"' || t.schemaname || '"' || '.' || '"' || t.objectname || '"',  'update') as update,
   pg_catalog.has_any_column_privilege(current_user, '"' || t.schemaname || '"' || '.' || '"' || t.objectname || '"',  'select') as select,
   pg_catalog.has_any_column_privilege(current_user, '"' || t.schemaname || '"' || '.' || '"' || t.objectname || '"',  'insert') as insert,
   pg_catalog.has_table_privilege(current_user, '"' || t.schemaname || '"' || '.' || '"' || t.objectname || '"',  'delete') as delete
 from (
   select schemaname, tablename as objectname from pg_catalog.pg_tables
   union
   select schemaname, viewname as objectname from pg_catalog.pg_views
   union
   select schemaname, matviewname as objectname from pg_catalog.pg_matviews
 ) t
 where t.schemaname !~ '^pg_'
   and t.schemaname <> 'information_schema'
   and pg_catalog.has_schema_privilege(current_user, t.schemaname, 'usage')
)
select t.*
from table_privileges t
-- @end
