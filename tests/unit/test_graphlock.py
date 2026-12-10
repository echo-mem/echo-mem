"""The lock key is a tenancy claim, so it is tested as one.

`attest()` says one account's writes must not be able to block another's. Under
`hashtext()` that is false at a rate the birthday bound gives exactly, and the
rate is not visible from any single write: two colliding scopes just wait for
each other and look slow. So these tests check the properties the claim rests
on - determinism, namespace separation, range - and then count actual
collisions over a corpus of realistic group ids rather than asserting the maths
and hoping the implementation matches it.
"""

from __future__ import annotations

import pytest
from psycopg.pq import TransactionStatus

from echo_memory.infra.graphlock import (
    lock_key,
    require_transaction,
)

INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1


class RecordingConnection:
    """Enough of a psycopg connection for the gate: it takes one lock and
    reads one status. Faked rather than opened, because what is under test is
    which statement the gate sends, and a real connection would make that a
    database test for no extra coverage."""

    def __init__(self, status=TransactionStatus.INTRANS):
        self.statements: list[tuple[str, tuple]] = []
        self.info = type("Info", (), {"transaction_status": status})()

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        return self


# --- the key ------------------------------------------------------------


def test_lock_key_is_deterministic():
    assert lock_key("graph", "echo_memory") == lock_key("graph", "echo_memory")


def test_lock_key_separates_namespaces():
    """`write_episode` and `attest()` take two locks for the same scope in one
    lock space. A third caller reusing either key would deadlock against code
    that does not mention it."""
    scope = "user:ayush:agent:claude"
    assert lock_key("episode", scope) != lock_key("attest", scope)
    assert lock_key("graph", scope) != lock_key("episode", scope)


def test_lock_key_fits_in_signed_64_bit():
    """pg_advisory_xact_lock takes bigint. A key outside that range is a
    NumericValueOutOfRange at the database, on the write path, under load."""
    for value in ["echo_memory", "", "a" * 4096, "user:x:shared", "é中\U0001f600"]:
        key = lock_key("graph", value)
        assert INT64_MIN <= key <= INT64_MAX, (value, key)


def test_lock_key_uses_the_whole_signed_range():
    """Both signs appear. A derivation that masked the top bit would pass every
    test above while halving the space, which is the bug this helper exists to
    fix one octave up."""
    keys = [lock_key("graph", f"scope-{i}") for i in range(200)]
    assert any(k < 0 for k in keys)
    assert any(k > 0 for k in keys)


def test_lock_key_does_not_collide_where_hashtext_would():
    """Measured, not argued. 400,000 group ids in this store's actual shape
    (`user:<u>:agent:<a>`), one fixed corpus, one fixed digest, so the counts
    below are exact rather than probable:

        width                collisions
        32 bit (hashtext)            22
        64 bit (lock_key)             0

    400,000 rather than a plausible 10,000 because 10,000 puts the expected
    number of colliding pairs at 1.16 and seeing zero at 31%, which is a test
    that passes by luck a third of the time. The int4 side is the same digest
    truncated, so both widths see identical inputs and only the width differs.
    0.2s."""
    ids = [f"user:u{i // 7}:agent:a{i % 7}" for i in range(400_000)]
    keys = [lock_key("episode", g) for g in ids]

    assert len(set(keys)) == len(ids), f"{len(ids) - len(set(keys))} collisions at 64 bit"
    assert len({k & 0xFFFFFFFF for k in keys}) == len(ids) - 22


# --- the limit ----------------------------------------------------------


# --- require_transaction -------------------------------------------------
#
# What is left of the graph wide write gate. The gate served one hazard -
# AGE's label catalogue was per graph, so two writers in two scopes met
# inside it - and the graph is two ordinary tables now, so it went with the
# extension. Its transaction check did not: every connection this package
# opens is autocommit, and a transaction scoped lock taken outside a
# transaction protects nothing while reading exactly like protection. That
# check is now a function three other callers use.


def test_require_transaction_refuses_an_idle_connection():
    """The whole point. `pg_advisory_xact_lock` on an idle autocommit
    connection is scoped to its own implicit statement transaction and is
    released before the next one runs."""
    conn = RecordingConnection(status=TransactionStatus.IDLE)
    with pytest.raises(RuntimeError, match="needs an open transaction"):
        require_transaction(conn, "a caller")
    assert conn.statements == [], "it sent a statement before refusing"


def test_require_transaction_allows_an_open_transaction():
    require_transaction(RecordingConnection(status=TransactionStatus.INTRANS), "a caller")


def test_require_transaction_names_the_caller():
    """The message has to say WHICH call was unprotected: the three callers
    are in three packages, and a traceback alone points at graphlock."""
    conn = RecordingConnection(status=TransactionStatus.IDLE)
    with pytest.raises(RuntimeError, match="attestation.attest"):
        require_transaction(conn, "attestation.attest")
