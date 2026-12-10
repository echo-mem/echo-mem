"""Lock keys wide enough not to collide, and a check that a lock can work.

## What used to be here, and why it is not

A graph-wide write gate. `write_episode` takes
`pg_advisory_xact_lock(hashtext('episode|' || group_id))` as the first
statement in its transaction, so two writers into ONE scope serialise. Two
writers in DIFFERENT scopes take different keys and proceed concurrently,
which is correct for everything this package owns: facts, nodes, the
attestation chain and the corpus statistics are all per scope and nothing
crosses.

Apache AGE's label catalogue was not per scope. `ag_catalog.ag_label` and
each backend's cache of it were per GRAPH, every scope's vertices lived in
one `echo_memory."Node"` table, and under concurrent writers AGE was
observed building a relation name out of garbage memory:

    relation "echo_memory.-775.1utterance" does not exist

`-775.1` is a mangled graphid and `utterance` is an entity type string, so
two unrelated values had reached one buffer. The gate existed to serialise
every writer in a deployment against that, cost 2.6x write throughput, and
was off unless an operator asked for it.

The graph is `public.graph_node` and `public.graph_edge` now. Two writers in
two scopes meet at row level and nowhere else, which is what ordinary MVCC
is for, so the hazard is gone and an escape hatch for a hazard that cannot
occur is worse than no escape hatch. `test_graph_concurrency.py` keeps the
incident on the record.

## What is still here

`lock_key`, because two namespaces hashed into one int4 collide about 1.2%
of the time per ten thousand and a collision is silent, and
`require_transaction`, because every connection this package opens is
autocommit and a transaction-scoped lock taken outside a transaction
protects nothing while reading exactly like protection.
"""

from __future__ import annotations

import hashlib

from psycopg.pq import TransactionStatus

from echo_memory.infra.logging import get_logger

_logger = get_logger("graphlock")

def lock_key(namespace: str, value: str) -> int:
    """A 64 bit advisory lock key for this value within this namespace.

    `hashtext()` returns int4, so the existing keys live in 2^32 values and
    two scopes can land on one. Chance of at least one colliding pair, by the
    birthday bound:

        scopes      32 bit (hashtext)        64 bit (here)
         1,000                0.0116%    1 in 36,914,751,044,020
        10,000                 1.157%       1 in 368,935,825,950
       100,000                68.781%         1 in 3,689,349,193
     1,000,000               ~100.00%            1 in 36,893,489

    1.2% at ten thousand scopes is not a corruption risk. It is a tenancy
    one, and it falsifies a claim this package makes out loud: attestation's
    `attest()` says it locks "per scope rather than global because scopes are
    tenants, and one account's writes must not be able to block another's",
    which two colliding group_ids make untrue. They would block each other
    for the duration of a write, silently, and look like ordinary latency.

    Namespaced because `attest()` and `write_episode` take two different locks
    in the same lock space for the same scope, and a third caller that reused
    one of their keys would deadlock against nothing visible in its own code.
    The namespace goes into the digest rather than being XORed in, so there is
    no arithmetic relationship between two namespaces' keys for the same value.

    Signed, because `pg_advisory_xact_lock(bigint)` is signed and the whole
    point is to use the range: folding the top bit away would halve it.
    """
    digest = hashlib.sha256(f"{namespace}\x00{value}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def require_transaction(conn, what: str) -> None:
    """Refuse to pretend. Raises unless `conn` has a transaction open.

    Every connection this package opens is autocommit, so a transaction
    scoped primitive taken outside `with conn.transaction():` is released
    before the next statement and protects nothing. That applies to
    `pg_advisory_xact_lock`, to `SELECT ... FOR UPDATE`, and to any pair of
    writes that has to land together.

    `graph_write_gate` has carried this check since two silent no-ops that
    returned success. It is a function here rather than a line there because
    the same mistake was later found in `cli/merge.merge`,
    `trust/verify.record` and `attestation.backfill`, none of which could
    reach it - a check that only one caller can use protects only one caller.
    """
    if conn.info.transaction_status == TransactionStatus.IDLE:
        raise RuntimeError(
            f"{what} needs an open transaction: a transaction scoped lock or "
            f"a read-modify-write taken outside one is released before the "
            f"next statement and protects nothing. Wrap it in "
            f"`with conn.transaction():`."
        )
