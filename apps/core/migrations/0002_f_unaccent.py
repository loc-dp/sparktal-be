from django.db import migrations

# An index needs an IMMUTABLE expression, and `unaccent` is only STABLE. Every name in the body
# carries its schema: `CREATE INDEX` and a restored `pg_dump` run it with an empty `search_path`.
# IMMUTABLE is a promise nobody checks: another Postgres image or a `pg_upgrade` can bring other
# `unaccent` rules, and the indexes then keep the old values and miss rows until a REINDEX
# (DEPLOY-VPSDIME.md §10).
CREATE = """
CREATE OR REPLACE FUNCTION f_unaccent(text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT
AS $$ SELECT public.unaccent('public.unaccent'::regdictionary, normalize($1, NFC)) $$;
"""


class Migration(migrations.Migration):
    """`f_unaccent(text)`, the accent-free form the search indexes of other apps are built on.

    A migration that indexes it must depend on this one: Postgres refuses to drop a function an
    index uses, so those indexes have to be reversed first.
    """

    dependencies = [("core", "0001_postgres_extensions")]

    operations = [migrations.RunSQL(CREATE, "DROP FUNCTION IF EXISTS f_unaccent(text)")]
