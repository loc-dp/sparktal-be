"""Search that ignores accents and case. The database folds the column and the typed term with the
same function, so a stored text always matches itself, whatever its characters."""

from functools import reduce
from operator import or_

from django.db.models import F, Func, Q, TextField, Value
from django.db.models.lookups import Contains, Exact, IContains


class Fold(Func):
    """`Đặng` → `dang`: no accents, lower case. The trigram indexes are built on this exact
    expression, so a search can only use them through it. `f_unaccent` comes from
    `core/0002_f_unaccent`.

    A change of `template` or of `f_unaccent` needs a new migration that rebuilds the three
    `*_fold_trgm` indexes: a new template leaves them unused, a new function leaves old values in
    them. No test would notice."""

    template = "lower(f_unaccent(%(expressions)s))"
    arity = 1
    output_field = TextField()


def matches(term: str, *fields: str) -> Q:
    """Rows where any of `fields` contains `term`, whatever the accents and case of either.

    `%`, `_` and a backslash in the term are ordinary characters. A term under three characters,
    or `fields` spread over several tables, cannot use a trigram index.
    """
    folded = Fold(Value(term))
    found = reduce(or_, (Q(Contains(Fold(F(field)), folded)) for field in fields))
    # A term of bare accents folds to nothing, which every text contains: look for it literally.
    # For any other term Postgres drops this condition while it plans the query.
    literal = reduce(or_, (Q(IContains(F(field), term)) for field in fields))
    return found & (~Q(Exact(folded, Value(""))) | literal)
