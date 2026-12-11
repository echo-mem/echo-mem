"""Which shape a call is, decided in one place and tested without a database.

`_listing` answers "did the caller name the facts by structure rather than by
content". Two things hang off it: whether a query string is required at all,
and whether the answer is ranked. Both failures are quiet. A predicate that
said False too often would reinstate "query must not be empty" for a call that
named an entity; one that said True too often would drop a real query on the
floor and return a recency list the caller never asked for.

It is a pure function over three arguments, so the whole truth table fits here
and costs nothing to run.
"""

from __future__ import annotations

import pytest

from echo_memory.retrieval.query_memory import _listing

CASES = [
    # query, digest, about, is a listing
    (None, False, ["X"], True),
    ("", False, ["X"], True),
    ("   ", False, ["X"], True),
    ("\n\t", False, ["X"], True),
    ("who", False, ["X"], False),
    # A digest is the same unranked shape over the whole scope, and takes the
    # same path, but it is not what this predicate names: it is already its own
    # flag, and a caller does not reach it by leaving something out.
    (None, True, ["X"], False),
    (None, True, None, False),
    # No `about` and no query is not a listing, it is the error that has always
    # been raised. This is the case that keeps the relaxation honest.
    (None, False, None, False),
    ("", False, None, False),
    ("who", False, None, False),
]


@pytest.mark.parametrize("query,digest,about,expected", CASES)
def test_the_truth_table(query, digest, about, expected):
    assert _listing(query, digest, about) is expected


def test_an_empty_about_list_is_not_a_listing():
    """`about=[]` is refused by _validate as a filter matching nothing. It must
    not reach the listing path first and turn into "the whole scope", which is
    the opposite of what an empty filter means."""
    assert _listing(None, False, []) is False
