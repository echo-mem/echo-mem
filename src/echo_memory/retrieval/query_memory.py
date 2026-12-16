"""query_memory: 2-signal retrieval (pgvector + full-text) fused with RRF
(see the design doc's Recommended Approach, v1a section). Both candidate
lists are pre-filtered to active facts (t_invalid IS NULL) before ranking,
not after: see MATHS.local.md §7 for why post-hoc filtering is wrong even
for a plain ranked list, not just for PPR's probability-mass case in v1b."""

import json
import math
import os
import re
import time
from datetime import UTC, datetime
from typing import NamedTuple

import numpy as np

from echo_memory import erasure
from echo_memory.index import config as index_config
from echo_memory.index import reader as index_reader
from echo_memory.infra.logging import get_logger, log_query_memory
from echo_memory.retrieval import authored, bm25, paths, ppr, salience
from echo_memory.retrieval.fusion import LIST_DEPTH, reciprocal_rank_fusion
from echo_memory.retrieval.fusion import K as RRF_K

DEFAULT_TOP_K = 10

# Facts whose entities seed the traversal. Wider is not obviously better: the
# tenth-ranked fact's neighbours are a long way from the question, and every
# seed adds its whole neighbourhood to a list that then has to outrank the
# content channels.
GRAPH_SEEDS = 5
MAX_TOP_K = 100

# Score floors: a ranker with nothing useful to say shouldn't cast a rank-1
# vote worth as much as a ranker's genuine top match (see MATHS.local.md
# §3). Lowered from an initial 0.3 after it silently hid a real result in
# manual testing: "what database" vs "using SQLite for now" scores 0.281
# with the real embedder, a genuine match, but below 0.3. Query-to-fact
# similarity (short colloquial question vs. a full sentence) runs lower
# than entity-name-to-entity-name similarity (§5's thresholds), so this
# can't reuse those values. Still a placeholder pending real calibration,
# deliberately conservative: hiding a real memory is worse than including
# a mediocre one, which RRF's fusion already discounts by rank anyway.
# Fallback only. The floor that actually runs is measured per store by
# `adaptive_cosine_floor` below; this is what a store too small to measure
# against falls back to.
COSINE_FLOOR = 0.15
TS_RANK_FLOOR = 0.0

# How many random query/fact pairs to sample when measuring the noise floor,
# and how many facts a store needs before measuring is better than guessing.
FLOOR_SAMPLE = 200
FLOOR_MIN_FACTS = 30
# The percentile of that noise distribution to sit above. 95 lets one in twenty
# unrelated facts through, which RRF then discounts by rank.
FLOOR_PERCENTILE = 95

# Maximal Marginal Relevance. 1.0 is pure relevance and reproduces the old
# behaviour; 0.0 is pure novelty and ignores the question. 0.7 keeps relevance
# dominant while breaking up runs of near-identical facts, which is the failure
# being fixed rather than a general preference for variety.
MMR_LAMBDA = 0.7

# Measured floor per scope, keyed by what the measurement depends on:
# {group_id: ((fact_count, max_edge_id), floor)}. Process-local and never
# invalidated by time - see adaptive_cosine_floor for why those are the key.
_FLOOR_CACHE: dict[str, tuple[tuple, float]] = {}


def reset_floor_cache() -> None:
    """Forget every measured floor. For tests that rebuild a scope in place."""
    _FLOOR_CACHE.clear()

# The sample now yields unordered pairs, so a store of FLOOR_MIN_FACTS facts
# gives n(n-1)/2 of them, not n**2. Comparing against the squared count would
# have demanded roughly twice the facts the constant names.
_MIN_PAIRS = FLOOR_MIN_FACTS * (FLOOR_MIN_FACTS - 1) // 2

_logger = get_logger("query_memory")


class ValidationError(Exception):
    pass


def _listing(query: str | None, digest: bool, about: list[str] | None) -> bool:
    """Is this the unranked shape: facts chosen by structure, not by content.

    True for `about` with no query. A digest is the same shape over the whole
    scope and takes the same path; this names the entity form because that is
    the one a caller has to be allowed to ask for by leaving something out.

    `about=[]` is NOT a listing. `_validate` refuses an empty list before this
    is reached, so the distinction is unreachable today - and it is written
    here anyway, because the two readings are opposites. An empty filter means
    "nothing matches"; a listing over no entity would mean "the whole scope".
    A change in validation order should not be able to turn one into the other.
    """
    return not digest and bool(about) and not (query or "").strip()


def _validate(
    query: str | None, top_k: int, digest: bool, as_of: int | None = None,
    about: list[str] | None = None, known_at: int | None = None,
    lexical_only: bool = False, include_superseded: bool = False,
) -> None:
    # A query is required unless something else says WHICH facts. A digest
    # says "all of them, newest first"; `about` says "these entities'".
    # Demanding a query string alongside `about` is what forced callers to
    # invent one broad enough to match everything, which is the fact-text
    # workaround `about` exists to replace.
    if not digest and about is None and (not query or not query.strip()):
        raise ValidationError("query must not be empty")
    if _listing(query, digest, about) and lexical_only:
        # Refused rather than ignored. lexical_only ranks by full text search,
        # and there is no text to search for.
        raise ValidationError("lexical_only needs a query")
    if include_superseded and (as_of is not None or known_at is not None):
        # Refused rather than given a meaning nobody chose. `include_superseded`
        # hangs the values a single-valued relation USED to hold off the one
        # it holds now. An as_of or known_at answer has no "now" to hang them
        # from: its facts are whatever was live at that instant, and "retired"
        # relative to a past instant is a different list from "retired". The
        # caller already has the tool for the past, which is as_of itself.
        raise ValidationError(
            "include_superseded describes the current value's history, so it "
            "cannot be combined with as_of or known_at. Ask as_of for what "
            "was true at an instant."
        )
    if not isinstance(top_k, int) or top_k < 1:
        raise ValidationError(f"top_k must be a positive integer, got {top_k!r}")
    if top_k > MAX_TOP_K:
        raise ValidationError(f"top_k must be at most {MAX_TOP_K}, got {top_k}")
    # Refused rather than coerced. A caller passing a date string or
    # milliseconds means something specific and getting a silently different
    # instant back is worse than being told. bool is rejected explicitly
    # because it is an int in Python and as_of=True is not a moment.
    if as_of is not None:
        if isinstance(as_of, bool) or not isinstance(as_of, int):
            raise ValidationError(
                f"as_of must be unix seconds as an integer, got {as_of!r}"
            )
        if as_of < 0:
            raise ValidationError(f"as_of must not be negative, got {as_of}")
    # Same rules, other axis. `as_of` asks what was true; `known_at` asks
    # what this store asserted. Giving both is the full bitemporal question
    # and is allowed.
    if known_at is not None:
        if isinstance(known_at, bool) or not isinstance(known_at, int):
            raise ValidationError(
                f"known_at must be unix seconds as an integer, got {known_at!r}"
            )
        if known_at < 0:
            raise ValidationError(f"known_at must not be negative, got {known_at}")
    if about is not None:
        if isinstance(about, str) or not isinstance(about, (list, tuple)):
            raise ValidationError(
                f"about must be a list of entity names, got {about!r}"
            )
        if not about:
            raise ValidationError("about must name at least one entity")
        if len(about) > MAX_ABOUT:
            # Refused, not truncated. A fact is an edge and an edge has two
            # endpoints, so "about these three entities" is not a narrow
            # question, it is one this model cannot express. Answering it with
            # an empty list would read as "nothing recorded".
            raise ValidationError(
                f"about takes at most {MAX_ABOUT} entities, because a fact joins "
                f"two of them, got {len(about)}"
            )
        for name in about:
            if not isinstance(name, str) or not name.strip():
                raise ValidationError(
                    f"about entity names must be non-empty strings, got {name!r}"
                )
        # `about` with `digest` used to be refused, on the grounds that the
        # digest statement did not carry the filter and would return other
        # entities' facts while the caller believed the answer was scoped.
        # That was true and is not any more: one statement serves both, so
        # the combination now answers correctly instead of erroring. It means
        # the same as `about` with no query, and a test asserts the two return
        # the same ids so they cannot drift into two answers.


# Bi-temporal reads.
#
# Every fact has carried t_valid and t_invalid since the first migration, and
# the read path has only ever asked "is it current". So the store pays to keep
# the whole history of what a scope believed and cannot answer one question
# about it, which is the first question a post mortem asks: what did we think
# was true when the decision was made.
#
# One predicate. A fact is live at an instant if it had started by then and
# had not yet been superseded.


def live_clause_sql(
    alias: str, as_of: int | None, known_at: int | None = None
) -> str:
    """Is this fact live at this instant, for one `graph_edge` alias.

    A fact has two times and this answers in either, or both. `as_of` asks
    what was TRUE at an instant: the `t_valid`/`t_invalid` window. `known_at`
    asks what this store ASSERTED at one: the `t_created`/`t_expired` window.

    The difference is the point. A fact corrected today because it was always
    wrong leaves valid time saying it was never true and transaction time
    saying this store believed it for a year. An audit asks the second
    question, and `as_of` alone could only ever answer the first.

    Both may be given, which is the full bitemporal query: what did we believe
    on Tuesday about what was true in March.

    Two plain `bigint` columns. It used to have an AGE sibling that read the
    same two values out of a property map through `->>`, and the pair were
    kept apart rather than merged behind a flag because passing the wrong
    alias to either produced SQL that referenced columns the other table does
    not have - a loud failure, which was the point. The sibling went with the
    last reader that used it; migration 0041 indexes both columns, so this
    form is reachable by the planner where the agtype one never was.

    `as_of=None` asks the current-time question, which is every caller that
    does not time travel.

    The instant is interpolated as an integer rather than bound as a
    parameter, and that needs saying because interpolating into SQL is
    normally the wrong answer. These queries mix this clause into statements
    whose other parameters are positional, and psycopg allows positional or
    named in one statement but not both; threading a new positional through
    every call site in the right order is the kind of change that goes wrong
    quietly. `int()` is a total function onto integers, so nothing that is
    not a number can reach the statement. The same reasoning and the same
    coercion are in `infra/db.py` for ef_search.

    `retrieval/scratchpad.py` holds the named-parameter twin, and says there
    why it is a copy. The two predicates must agree, boundaries included.
    """
    if as_of is None and known_at is None:
        return f"{alias}.t_invalid IS NULL"
    parts = []
    if as_of is not None:
        parts.append(_window(alias, "t_valid", "t_invalid", int(as_of)))
    if known_at is not None:
        # A fact written before the transaction-time migration has t_created
        # backfilled from t_valid, so this window is answerable over the whole
        # store rather than only over facts written since.
        parts.append(_window(alias, "t_created", "t_expired", int(known_at)))
    return "(" + " AND ".join(parts) + ")"


def _window(alias: str, opened: str, closed: str, moment: int) -> str:
    """One half-open window over two bigint columns.

    Half open at the close, like the predicate it replaced: a fact whose
    window closed exactly at `moment` is already gone at `moment`.
    """
    return (
        f"({alias}.{opened} <= {moment} "
        f"AND ({alias}.{closed} IS NULL OR {alias}.{closed} > {moment}))"
    )


def _mmr_select(conn, group_id: str, ranked_ids: list[str], top_k: int) -> list[str]:
    """Pick top_k that are relevant AND not near-duplicates of each other.

    OFF BY DEFAULT, because it was measured and it made retrieval worse. Over
    219 cases on the author's store:

        no MMR    R@3 0.703   R@5 0.758   MRR 0.605   1,103 tokens
        MMR 0.7   R@3 0.653   R@5 0.717   MRR 0.594   1,103 tokens

    Five points of R@3 and eleven of MRR, for no token saving at all. The
    saving was the entire argument, and it does not exist: the response returns
    top_k facts either way, so MMR substitutes which facts rather than
    returning fewer. It would only pay if it let the caller ask for a smaller
    top_k, which nothing does.

    Kept rather than deleted because the reasoning is sound and the measurement
    is about THIS store: near-duplicates here are rare, so there is little
    redundancy to trade away and the trade only costs relevance. Splitting
    claim from detail would shorten every embedded text and change that
    profile, and this is worth re-measuring then. Turn it on with use_mmr=True
    and run the eval before believing it.

    The ranked list is scored purely on similarity to the query, so several
    phrasings of one fact all score well and all get selected. The user pays
    for every one of them in injected tokens and learns nothing from the second
    onwards - the same failure the capture queue has, arriving through
    retrieval instead.

    Standard MMR: repeatedly take the candidate maximising
        lambda * rel(d) - (1 - lambda) * max_{s in selected} sim(d, s)
    Relevance is the fused rank, already computed. Similarity between
    candidates comes from the embeddings that are already stored, so this costs
    one extra query and no model calls.

    Falls back to the plain ranked order if the embeddings cannot be read - a
    less diverse answer is much better than no answer.
    """
    if len(ranked_ids) <= 1 or top_k <= 1:
        return ranked_ids[:top_k]

    try:
        rows = conn.execute(
            """SELECT edge_id::text, embedding FROM public.fact_embedding
               WHERE group_id = %s AND edge_id::text = ANY(%s)""",
            (group_id, list(ranked_ids)),
        ).fetchall()
    except Exception:  # noqa: BLE001 - see docstring
        _logger.warning("mmr_skipped", extra={"reason": "embeddings unreadable"})
        return ranked_ids[:top_k]

    # pgvector hands back a Vector, not a list, and it is not iterable.
    vectors = {
        edge_id: (vec.to_list() if hasattr(vec, "to_list") else list(vec))
        for edge_id, vec in rows
    }
    if len(vectors) < len(ranked_ids):
        # Some candidate has no embedding; ranking it against the others would
        # be arbitrary. Not worth a partial reorder.
        return ranked_ids[:top_k]

    # Relevance from position: the list is already in fused-score order, and
    # only the ordering matters to MMR, not the scale.
    relevance = {eid: 1.0 - (i / len(ranked_ids)) for i, eid in enumerate(ranked_ids)}

    def cosine(a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        return dot / (na * nb) if na and nb else 0.0

    selected: list[str] = [ranked_ids[0]]
    remaining = [e for e in ranked_ids[1:]]
    while remaining and len(selected) < top_k:
        best, best_score = None, None
        for candidate in remaining:
            redundancy = max(
                cosine(vectors[candidate], vectors[chosen]) for chosen in selected
            )
            score = MMR_LAMBDA * relevance[candidate] - (1 - MMR_LAMBDA) * redundancy
            if best_score is None or score > best_score:
                best, best_score = candidate, score
        selected.append(best)
        remaining.remove(best)
    return selected


def adaptive_cosine_floor(conn, group_id: str) -> float:
    """The similarity an unrelated fact actually scores in THIS store.

    A fixed 0.15 was measured to sit inside the noise rather than above it:
    unrelated-fact similarity in this store runs 0.084-0.163 with sd
    0.078-0.135, so a floor at 0.15 admits roughly half of everything. That is
    why an abstract question returns cron bugs - the floor was never filtering.

    Measuring beats picking a better constant. The right value depends on the
    embedder, the length of the facts and the subject matter, all of which
    differ per store and drift as one grows.

    **This is a heuristic, not a calibrated false-admission rate**, and the gap
    between those two was overstated until a reviewer took the derivation
    apart. Three assumptions stand between the 95th percentile of this sample
    and "5% of unrelated facts get through":

      - Random pairs are not unrelated pairs. Two facts from one project, a
        repeated constraint and its paraphrase all enter the sample and pull
        the percentile up. Nothing here excludes them; only a fact against
        itself is excluded.
      - Fact-to-fact similarity is not query-to-fact similarity. The floor is
        applied to a query scored against a fact, and calibrated on a fact
        scored against a fact. Short identifiers and natural-language questions
        do not have to behave alike.
      - An empirical quantile is not a future rate. It carries sampling error,
        and _vector_candidates admits score >= floor, so ties land inside.

    What it does deliver is a floor that moves with the store instead of a
    constant measured once on somebody else's data, which is what 0.15 was.

    **The sample is stable, not random.** It used to be `ORDER BY random()`,
    which redrew on every call - so the floor moved between 0.408 and 0.431 on
    one store, the admitted candidate set moved with it, and identical queries
    returned different answers. Three of ten evaluation questions changed their
    result list across three identical runs, which made every number measured
    through this function irreproducible and put floor-sampling noise inside
    the difference between two configurations being compared. Ordering by a
    hash of the id draws the same arbitrary subset every time: still arbitrary,
    no longer different on each call.

    Falls back to COSINE_FLOOR on a store too small to measure - under
    FLOOR_MIN_FACTS the sample is mostly noise about noise.

    Memoised per scope for the life of the process. The sample is fixed now, so
    recomputing returns the same number at a cost worth 41% of a query - the
    cross join dominated everything else the read path does.

    The cache key is the scope's fact count and highest edge id, not a timer.
    Those are what the answer depends on: graph ids only ever increase, and a
    fact is never edited in place - supersession writes a new edge - so a store
    whose count and maximum id both match is the store that was measured.
    `reset_floor_cache()` exists for tests, which are the one place that can
    rebuild a scope from nothing and land on the same pair by construction.
    """
    fingerprint = conn.execute(
        # graphid has no max(), and no direct cast to bigint either - it goes
        # through text. Same trap that once turned a targeted DELETE into a
        # full one.
        "SELECT count(*), coalesce(max(edge_id::text::bigint), 0) "
        "FROM public.fact_embedding WHERE group_id = %s",
        (group_id,),
    ).fetchone()
    cached = _FLOOR_CACHE.get(group_id)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]

    row = conn.execute(
        """
        WITH sampled AS (
            SELECT edge_id, embedding FROM public.fact_embedding
            WHERE group_id = %s ORDER BY md5(edge_id::text) LIMIT %s
        ), pairs AS (
            SELECT -(a.embedding <#> b.embedding) AS sim
            FROM sampled a, sampled b
            -- Every unordered pair once, and never a fact against itself,
            -- which scores 1.0 and would drag the percentile up.
            --
            -- Comparing edge_id rather than the vectors is what makes that
            -- sentence true. `a.embedding <> b.embedding` counted each
            -- unordered pair TWICE - a cross join yields (a,b) and (b,a), so
            -- 50 facts gave 2450 rows where 1225 exist - and it dropped two
            -- distinct facts that happen to embed identically, which are
            -- precisely the near-duplicate pairs the percentile should see.
            WHERE a.edge_id < b.edge_id
        )
        SELECT count(*), percentile_cont(%s) WITHIN GROUP (ORDER BY sim)
        FROM pairs
        """,
        (group_id, FLOOR_SAMPLE, FLOOR_PERCENTILE / 100.0),
    ).fetchone()

    if not row or not row[0] or row[1] is None:
        _FLOOR_CACHE[group_id] = (fingerprint, COSINE_FLOOR)
        return COSINE_FLOOR
    n_pairs, percentile = row
    # n_pairs counts unordered pairs, so FLOOR_MIN_FACTS facts clear this bar.
    if n_pairs < _MIN_PAIRS:
        _FLOOR_CACHE[group_id] = (fingerprint, COSINE_FLOOR)
        return COSINE_FLOOR
    # A lower bound, and the reason given for it here used to be backwards: it
    # said a store of near-identical facts would measure a floor near zero.
    # Under cosine, near-identical facts score near ONE, so such a store
    # measures a very high percentile and this max() does nothing. The case it
    # actually guards is the opposite - a store whose facts are mutually
    # dissimilar, or a sample degenerate enough to put the quantile under a
    # value already known to be too permissive.
    floor = max(COSINE_FLOOR, float(percentile))
    _FLOOR_CACHE[group_id] = (fingerprint, floor)
    return floor


# Held as a constant so the test that checks this query is still indexable
# runs EXPLAIN on the same text the function executes, rather than on a copy
# that can drift away from it. See tests/integration/test_vector_index.py.
VECTOR_CANDIDATE_SQL = """
        SELECT fe.edge_id::text, -(fe.embedding <#> %s::vector) AS score
        FROM public.fact_embedding fe
        JOIN public.graph_edge f ON f.edge_id = fe.edge_id
        WHERE fe.group_id = %s
          AND {live}
          {only}
        ORDER BY fe.embedding <#> %s::vector
        LIMIT %s
        """


VECTOR_ONLY_CLAUSE = "AND fe.edge_id::text = ANY(%s)"


def vector_candidate_sql(
    as_of: int | None = None, only: bool = False, known_at: int | None = None
) -> str:
    """The shipped vector query, rendered.

    One function knows which placeholders this template has, because a
    template filled in by two callers who each have to remember the full set
    is a trap that has now sprung twice. When `{live}` was added for as-of
    reads, the index test kept executing the raw template and sent a literal
    brace to Postgres; when `{only}` was added for entity scoping, that same
    test raised KeyError because it still filled in only the placeholder it
    knew about. Both times the test carried a comment warning about exactly
    the thing that broke it, which is what tells you the comment was not the
    fix.
    """
    return VECTOR_CANDIDATE_SQL.format(
        live=live_clause_sql("f", as_of, known_at),
        only=VECTOR_ONLY_CLAUSE if only else "",
    )


def _vector_candidates(
    conn, group_id: str, embedding: list[float], limit: int, floor: float | None = None,
    scores: dict[str, float] | None = None, as_of: int | None = None,
    only: list[str] | None = None, known_at: int | None = None,
) -> list[str]:
    """Ids, best first. Pass `scores` to also collect the cosine similarity
    this already computed and then threw away - the one number in this system
    a caller can threshold on, because unlike a fusion score it means the same
    thing from one query to the next."""
    if floor is None:
        floor = adaptive_cosine_floor(conn, group_id)

    # Echo Index first, when it is switched on and this scope has a segment.
    #
    # The fallback below is not an error path, it is the normal path for any
    # scope that has not been built yet, and it has to stay exactly what it
    # was: the whole rollout story for replacing the storage engine under a
    # live read is that turning the flag off puts everything back.
    # A `known_at` read never goes through the index. The segment carries
    # `t_valid` and `t_invalid` and nothing else, so it can answer what was
    # TRUE at an instant and has no way to answer what this store ASSERTED at
    # one. Passing the question to it would not fail; it would return the
    # valid-time answer to a transaction-time question, which is a wrong
    # answer that looks exactly like a right one.
    #
    # Declining is cheap: the SQL path below is the same path every scope
    # without a segment already takes, and an audit asking `known_at` is not
    # the hot read. Widening the segment format is the alternative, and it
    # costs a rebuild of every segment in every deployment for a query nobody
    # runs in a loop.
    if index_config.enabled() and known_at is None:
        hits = index_reader.scoped_search(
            conn,
            index_config.root(),
            group_id,
            np.asarray(embedding, dtype=np.float32),
            limit,
            now=int(time.time()),
            as_of=as_of,
            floor=floor,
            only=(
                None if only is None
                else np.asarray([int(e) for e in only], dtype=np.int64)
            ),
        )
        if hits is not None:
            ranked = [(str(h.edge_id), h.score) for h in hits]
            if scores is not None:
                scores.update(dict(ranked))
            return [edge_id for edge_id, _ in ranked]

    # ORDER BY the distance and NOTHING else. pgvector's HNSW index can only
    # answer `ORDER BY <distance> LIMIT n`; a second sort key makes the whole
    # clause unindexable, and the planner falls back to reading every
    # embedding in the scope and sorting them.
    #
    # There WAS a second key here - `, fe.edge_id`, added so two facts at an
    # identical distance always resolved the same way. It cost the index.
    # Measured on a real 38,169 fact scope: 52.47ms doing the full scan
    # against 3.85ms using the index, and the scan is O(n), so ten times the
    # facts is half a second on every query. The determinism it bought is
    # still wanted and is now applied below, where it costs nothing.
    # A filtered index scan is safe here because hnsw.iterative_scan is set to
    # strict_order in infra/db.py: without it the scan stops at the first
    # candidate batch and silently returns fewer rows than the LIMIT asked for.
    params: list = [embedding, group_id]
    if only is not None:
        params.append([str(e) for e in only])
    params += [embedding, limit]
    rows = conn.execute(
        vector_candidate_sql(as_of=as_of, only=only is not None, known_at=known_at),
        params,
    ).fetchall()
    # The tiebreak, moved out of SQL. Sorting by (-score, edge_id) reproduces
    # what the old ORDER BY produced - best first, ties resolved by id - on a
    # list of at most LIST_DEPTH rows, which is free. Python's sort is stable,
    # so rows that were already ordered by the index keep that order.
    ranked = sorted(
        ((edge_id, float(score)) for edge_id, score in rows if score >= floor),
        key=lambda row: (-row[1], row[0]),
    )
    if scores is not None:
        scores.update(dict(ranked))
    return [edge_id for edge_id, _ in ranked]



# How many of the best-ranked facts seed the session expansion. Small on
# purpose: every seed drags in a whole conversation, and the fifth-ranked
# fact's conversation is already a long way from the question.
SESSION_SEEDS = 3


def _session_candidates(
    conn, group_id: str, seed_edge_ids: list[str], limit: int,
    as_of: int | None = None, known_at: int | None = None,
) -> list[str]:
    """The rest of the conversation the best-ranked facts came from.

    Measured on BEAM 100K, 2026-11-08, over 400 questions people wrote:

        ability                  session@10   hit@10     gap
        instruction_following         0.975    0.100   0.875
        preference_following          0.974    0.308   0.667
        event_ordering                0.828    0.256   0.571
        summarization                 0.894    0.528   0.367

    The right conversation came back 94.5% of the time overall and the right
    line in it 62.1% of the time. For instruction following those numbers are
    97.5% and 10%: retrieval is not lost, it arrives and then picks the wrong
    lines. Four abilities, 160 of 400 questions, sit in that state.

    The reason is visible in the questions. "Have I been following the
    approach I said I would?" does not quote the instruction it is asking
    about, so nothing in the instruction's own text resembles the question,
    while every turn discussing the topic does. Similarity ranking cannot
    close that, and no amount of a larger k fixes a ranking that puts the
    answer below everything about its subject.

    What can is this: the session is already found. A conversation is a unit
    somebody wrote in one sitting, `write_episode` has always taken one, and
    every fact records it in `provenance.session_id`. If the query matched a
    fact in a session, the rest of that session is where an unquoted
    instruction, a stated preference, or the turn before an event lives.

    Ordered by the seed they came from, like the graph hop, and by edge id
    within a seed - arbitrary as relevance and FIXED, so a rerun scores the
    same thing twice.
    """
    if not seed_edge_ids:
        return []
    # Both axes, because this channel is fused with the content channels
    # and a reader that bound only valid time would walk the session as it
    # stands today while they answered at an earlier belief - two states of
    # knowledge in one answer, with nothing in it saying so.
    live = live_clause_sql("f", as_of, known_at)
    rows = conn.execute(
        f"""WITH seeds AS (
                SELECT e.edge_id AS seed,
                       e.provenance ->> 'session_id' AS session
                  FROM public.graph_edge e
                 WHERE e.edge_id = ANY(SELECT unnest(%s::text[])::bigint)
            )
            SELECT seeds.seed::text, f.edge_id::text
              FROM seeds
              JOIN public.graph_edge f
                ON f.provenance ->> 'session_id' = seeds.session
             WHERE f.group_id = %s
               AND seeds.session IS NOT NULL
               AND {live}""",
        ([str(i) for i in seed_edge_ids], group_id),
    ).fetchall()

    order = {edge_id: i for i, edge_id in enumerate(seed_edge_ids)}
    found: dict[str, int] = {}
    for seed, edge_id in rows:
        member = str(edge_id)
        if member in order:
            # A seed is already in the content lists. Re-ranking a fact
            # against itself is what the fusion is for.
            continue
        rank = order[str(seed)]
        if member not in found or rank < found[member]:
            found[member] = rank
    return [e for e, _ in sorted(found.items(), key=lambda kv: (kv[1], int(kv[0])))][:limit]


def _graph_candidates(
    conn, group_id: str, seed_edge_ids: list[str], limit: int,
    as_of: int | None = None, known_at: int | None = None,
) -> list[str]:
    """Facts one hop from the facts a query already found.

    The graph has been stored since the first migration and the read path has
    never walked it: retrieval is a vector list and a lexical list fused, and
    AGE holds a structure nothing reads. This is the third list.

    A question like "how are X and Y related?" has no single fact as its
    answer, and the multihop shape of the eval scores exactly that at MRR 0.212
    against 0.672-0.970 for the one-hop shapes. Expanding from what was found
    is the cheapest thing that could close it: if a query retrieves a fact
    about X, the facts sharing X's node are the next place the answer can be.

    Ranked by the seed they came from, so a neighbour of the best-ranked fact
    outranks a neighbour of the fifth. Seeds themselves are excluded - they are
    already in the other lists, and re-ranking a fact against itself is what
    reciprocal rank fusion is for.

    Neighbours of ONE seed all carry that seed's rank, so their order among
    themselves is a second decision and it used to be made by accident: the
    rows arrived in whatever order Postgres produced, Python's stable sort kept
    it, and the result was truncated at LIST_DEPTH. That is unspecified output
    feeding a measurement - it can move between runs, plans or a vacuum. They
    are ordered by edge id within a seed now. Edge id is arbitrary as a
    relevance signal and that is the point: it is arbitrary and FIXED, so a
    rerun of the eval scores the same thing twice. A relevance-based tiebreak
    would be better and is a different change, one that has to be measured.
    """
    if not seed_edge_ids:
        return []
    # Read off the edge table rather than through Cypher. `MATCH (n)-[n2:FACT]-(m)`
    # leaves both the pattern and the relationship unbound, so AGE expands every
    # FACT edge in the database against every seed before applying the filter.
    # Measured 2026-09-21 on a 376 fact scope in a 1,751 edge database: 58,356ms
    # with graph_hops=1 against 44ms without, which is 1,300x for a hop that is
    # supposed to be the cheap way to answer a two fact question.
    #
    # That is the same defect already fixed twice in this codebase, in
    # neighbourhood._adjacent and neighbourhood._endpoints, and its cost here
    # was hidden because the feature it makes unusable is off by default.
    #
    # fact_group_start_idx and fact_group_end_idx, both (group_id, start_id) and
    # (group_id, end_id), have existed since migration 0013. This is the query
    # they were built for.
    #
    # The seeds CTE filters on group_id too, and that matters more now than it
    # did. While retrieval was single scope the seeds could only ever come from
    # this scope's own candidate lists, so filtering them was redundant. With
    # query_across fanning out over several scopes, a seed list is assembled
    # from several, and an unfiltered seeds CTE would walk from one scope's
    # nodes into another's neighbourhood. The neighbour filter below would
    # still refuse to RETURN the foreign edge, so this was never a leak - but
    # "cannot return it" is a weaker guarantee than "never walks there", and
    # the cost of the stronger one is one indexed predicate.
    live_n2 = live_clause_sql("n2", as_of, known_at)
    rows = conn.execute(
        f"""WITH seeds AS (
                SELECT e.edge_id AS seed, e.start_id, e.end_id
                FROM public.graph_edge e
                WHERE e.edge_id = ANY(%s::text[]::bigint[])
                  AND e.group_id = %s
            ),
            ends AS (
                SELECT seed, start_id AS node FROM seeds
                UNION ALL
                SELECT seed, end_id AS node FROM seeds
            )
            SELECT ends.seed::text, n2.edge_id::text
            FROM ends
            JOIN public.graph_edge n2
              ON (n2.start_id = ends.node OR n2.end_id = ends.node)
            WHERE n2.group_id = %s
              AND {live_n2}""",
        ([str(i) for i in seed_edge_ids], group_id, group_id),
    ).fetchall()

    order = {edge_id: i for i, edge_id in enumerate(seed_edge_ids)}
    found: dict[str, int] = {}
    for seed, edge_id in rows:
        neighbour = str(edge_id)
        if neighbour in order:
            continue
        rank = order.get(str(seed), len(order))
        if neighbour not in found or rank < found[neighbour]:
            found[neighbour] = rank
    return [
        e for e, _ in sorted(found.items(), key=lambda kv: (kv[1], int(kv[0])))
    ][:limit]


def _any_term_tsquery(terms: list[str]) -> tuple[str, list[str]]:
    """An OR-of-terms tsquery, built by OR-ing per-term plainto_tsquery calls.

    websearch_to_tsquery ANDs every term, which is right when the query is a
    deliberate search and wrong when it is a whole sentence somebody typed at
    an agent: "is chat-module-api dev or prod" requires every one of chat,
    modul, api, dev and prod to appear in the same fact, and a fact that says
    exactly the right thing still misses because the hostname tokenises as one
    token and never yields a bare 'api'. Measured, not assumed - that prompt
    matched nothing against a fact written to answer it.

    Each term still goes through plainto_tsquery rather than being pasted into
    a to_tsquery string, so user text is never interpreted as tsquery syntax.
    That is the rule the design doc's security review set and it survives here:
    the OR is composed from sanitised pieces, not from raw input."""
    placeholders = " || ".join(["plainto_tsquery('english', %s)"] * len(terms))
    return f"({placeholders})", terms


# Words too common to carry signal, on top of Postgres's own stopwords. A
# prompt is full of them and each one drags in unrelated facts.
_NOISE_TERMS = frozenset(
    ["the", "a", "an", "is", "are", "was", "were", "be", "do", "does", "did", "can", "could", "should", "would", "will", "what", "why", "how", "when", "where", "who", "which", "this", "that", "these", "those", "and", "or", "not", "for", "from", "with", "about", "into", "you", "your", "we", "our", "it", "its", "me", "my", "please", "help", "need", "want"]
)
MAX_TERMS = 12


def prompt_terms(prompt: str) -> list[str]:
    """The words worth searching for in a typed prompt."""
    seen, terms = set(), []
    for raw in re.split(r"[^\w.\-/]+", prompt.lower()):
        word = raw.strip("-./")
        if len(word) < 3 or word in _NOISE_TERMS or word in seen:
            continue
        seen.add(word)
        terms.append(word)
    return terms[:MAX_TERMS]


# Whether the lexical channel ranks by BM25 or by ts_rank.
#
# On, because the eval said so rather than because it sounded right. Paired
# bootstrap over per-case differences on a real store:
#
#     shape           shipping   + BM25     dMRR              95% CI    tokens
#     entity_pair        0.626    0.654   +0.0271  [+0.0083,+0.0481]  1859>1599
#     entity_single      0.662    0.652   -0.0100  [-0.0308,+0.0108]  1694>1473
#     prose              0.967    0.963   -0.0037  [-0.0103,+0.0022]  1817
#     multihop           0.205    0.232   +0.0271  [+0.0166,+0.0381]  1918>1667
#
# Two shapes clear of zero, two inside noise, none regressing, and every
# shape answering in 12 to 20% fewer tokens.
#
# Set ECHO_MEMORY_LEXICAL_BM25=0 to go back to ts_rank. It is still the
# fallback for any scope without usable statistics, so this is a preference
# rather than a requirement.
LEXICAL_BM25 = os.environ.get("ECHO_MEMORY_LEXICAL_BM25", "1").lower() in (
    "1", "true", "yes",
)

# Whether how often a fact has been recalled enters the ranking. Off until
# the eval says otherwise, like every other change to what a query returns.
USE_SALIENCE = os.environ.get("ECHO_MEMORY_SALIENCE", "").lower() in ("1", "true", "yes")

# Whether an unspecified graph_hops asks the router or stays off. Off by
# default for the same reason BM25 is: this changes which facts a query
# returns, and the hop it turns on is the one measured at -0.142 MRR when it
# was on for everybody.
ROUTE_EXPANSION = os.environ.get("ECHO_MEMORY_ROUTE_EXPANSION", "").lower() in (
    "1", "true", "yes",
)

# Whether the fused candidates are reordered by similarity to the query before
# being truncated. Off until the eval says otherwise, like every other change
# to what a query returns.
RERANK = os.environ.get("ECHO_MEMORY_RERANK", "").lower() in ("1", "true", "yes")

# Whether the chain between two entities the query named enters as its own
# ranked list. ON by default, which makes it the first graph expansion in this
# project to earn that.
#
# This is not the graph hop and does not turn it on. The hop expands to every
# fact touching either endpoint of a seed; this returns the edges of a path and
# returns them adjacent, which is the distinction retrieval/paths.py exists to
# test.
#
# The eval it had to beat, at n=259 multihop against shipping: MRR 0.242 ->
# 0.327, a gain of +0.0847 with 95% CI [+0.068,+0.102]; R@3 0.398 -> 0.629;
# R@10 +0.0579 [+0.027,+0.089]. The graph hop over the identical cases scores
# -0.0290 [-0.049,-0.008]. Every control shape moves +0.0000 [+0.000,+0.000]
# exactly, which is what makes defaulting it on safe: the shapes it does not
# help, it does not touch.
#
# Set ECHO_MEMORY_PATHS=0 to turn it off.
USE_PATHS = os.environ.get("ECHO_MEMORY_PATHS", "1").lower() in ("1", "true", "yes")

# How deep a chain may be. Two is the shape the harness scores. See
# retrieval/paths.py for why three is available and not enabled.
PATH_DEPTH = int(os.environ.get("ECHO_MEMORY_PATH_DEPTH", paths.DEFAULT_MAX_DEPTH))

# Whether facts near the entities a query named enter as their own ranked
# list, ordered by Personalised PageRank. OFF by default, unlike the path
# channel above, because nothing has measured it yet: it is the candidate
# mechanism for `entity_single`, the shape the path channel deliberately
# does not serve, and the bar it has to clear is the one hop expansion's
# -0.099 MRR on that shape. Three previous expansion experiments shipped
# off for exactly this reason, and this one does not get an exemption for
# having a better name than the hop. See retrieval/ppr.py.
#
# Set ECHO_MEMORY_PPR=1 to turn it on, or pass use_ppr=True, which is what
# `eval --ablate` does.
USE_PPR = os.environ.get("ECHO_MEMORY_PPR", "").lower() in ("1", "true", "yes")

# What the graph hop is allowed to traverse when it runs.
#
# `structural` is the hop as it has always been: every fact touching either
# entity of a fact that matched. It is what measured -0.099 to -0.142 MRR on
# three of four shapes.
#
# `authored` traverses only an edge a caller typed as a relation between
# claims - today, one carrying a causal_hint - and then the facts on the far
# end of it. See retrieval/authored.py for why that distinction is the one
# SoMem's graph view rests on, and for the reason this cannot be measured on
# real data yet: 6 authored links across 2,001 facts.
#
# This selects what the hop walks. It does not turn the hop on; graph_hops and
# ECHO_MEMORY_ROUTE_EXPANSION still do that, and both are still off.
EXPANSION_STRUCTURAL = "structural"
EXPANSION_AUTHORED = "authored"
EXPANSIONS = (EXPANSION_STRUCTURAL, EXPANSION_AUTHORED)
EXPANSION = os.environ.get("ECHO_MEMORY_EXPANSION", EXPANSION_STRUCTURAL).strip().lower()
if EXPANSION not in EXPANSIONS:
    # Loudly, at import. A misspelt value that silently fell back to
    # structural would be a setting that is right while the behaviour it names
    # is absent, which this project has shipped twice and caught late both
    # times.
    raise ValueError(
        f"ECHO_MEMORY_EXPANSION={EXPANSION!r} is not one of {list(EXPANSIONS)}"
    )

# Whether verification state is allowed to affect a read, and whether derived
# lessons enter as a channel. Both default OFF, which is not timidity: every
# existing store has no verification rows at all, so turning these on by
# default would change nothing for anybody except by adding two queries per
# read. They become worth defaulting on when a store has verifications in it,
# which is a decision for a release note rather than for this constant.
#
# The split between them matters. TRUST_RETRIEVAL does two different things -
# it SUPPRESSES rejected facts, which is authoritative, and it reweights the
# rest, which is advisory. LESSONS only ever reweights. Nothing here can add a
# candidate; see trust/states.py and salience.py for why that restraint is the
# whole design.
TRUST_RETRIEVAL = os.environ.get("ECHO_MEMORY_TRUST_RETRIEVAL", "").lower() in (
    "1", "true", "yes",
)
LESSON_CHANNEL = os.environ.get("ECHO_MEMORY_LESSONS", "").lower() in (
    "1", "true", "yes",
)


def _trust():
    """The verification module, or None when it is not installed.

    Imported lazily and tolerantly on purpose. The intelligence capabilities
    ship as separate modules and a self-hosted install may be running a build
    without them; a read path that raises ImportError because an optional
    feature is absent is worse than one that simply does not apply it.
    """
    try:
        from echo_memory.trust import verify
    except ImportError:
        return None
    return verify


def _lessons():
    try:
        from echo_memory.intelligence import lessons
    except ImportError:
        return None
    return lessons


# Whether a query also returns the rest of the conversation its best results
# came from. Off until the eval says otherwise, like every other change to
# what a query returns. The measurement that motivates it is in
# _session_candidates and in docs/BENCHMARKS.md.
EXPAND_SESSIONS = os.environ.get("ECHO_MEMORY_EXPAND_SESSIONS", "").lower() in (
    "1", "true", "yes",
)


def needs_expansion(conn, group_id: str, query: str) -> bool:
    """Whether this question needs a second fact to answer it.

    The first version of this router asked "does the query name two
    entities", and measuring it is what showed the question was wrong.
    entity_pair cases name two entities AND are answered by the single edge
    between them, so routing them to expansion did precisely the thing the
    ablation says costs -0.142 MRR. Naming two things is not the signal.

    Being UNCONNECTED is. If the two named entities already share an edge,
    one fact answers the question and its neighbours are noise. If the store
    holds both and no edge joins them, then whatever relates them is a path,
    and a path is the one thing the content channels cannot retrieve: they
    rank facts by resemblance to the query, and the middle of a chain
    resembles the question least.

    That is also what the eval measured. Expansion helped exactly one shape,
    multihop, raising recall@10 from 0.635 to 0.769, and multihop cases are
    built from two facts that do not share an edge.

    Exact lexical containment for the name match, not embedding similarity. A
    near match would make the router its own retrieval problem with its own
    threshold to calibrate, and this system already has one threshold whose
    confidence interval includes chance.
    """
    words = sorted(set(prompt_terms(query)))
    if len(words) < 2:
        return False
    rows = conn.execute(
        """SELECT n.node_id
              FROM public.graph_node n
             WHERE n.group_id = %s
               AND EXISTS (
                   SELECT 1 FROM unnest(%s::text[]) AS w
                    WHERE position(w IN lower(n.name)) > 0
               )
             LIMIT 8""",
        (group_id, words),
    ).fetchall()
    if len(rows) < 2:
        return False
    node_ids = [str(r[0]) for r in rows]
    (connected,) = conn.execute(
        """SELECT count(*)
              FROM public.graph_edge e
             WHERE e.group_id = %s
               AND e.t_invalid IS NULL
               AND e.start_id::text = ANY(%s)
               AND e.end_id::text = ANY(%s)""",
        (group_id, node_ids, node_ids),
    ).fetchone()
    return int(connected) == 0


# An edge has two endpoints, so a fact is about at most two entities. Asking
# for three is not a narrow query with no answer, it is a question this data
# model cannot express, and answering it with an empty list would look like
# "nothing recorded" instead of "you asked for something impossible".
MAX_ABOUT = 2


class AboutScope(NamedTuple):
    """What an `about` resolution found, both halves of it.

    `edge_ids` empty means "no fact here"; `unresolved` non-empty means "no
    entity here". They used to be the same empty list, and a caller could not
    tell "we hold nothing about this customer" from "you spelled the customer
    wrong" - which are opposite instructions about what to do next.

    Both come out of the one resolution rather than a second query that
    re-derives which names exist. A second copy of a derivation has gone blind
    twice in this codebase; one pass that returns both answers cannot
    disagree with itself.
    """

    edge_ids: list[str]
    unresolved: list[str]


def _about_edge_ids(
    conn, group_id: str, about: list[str], as_of: int | None = None,
    known_at: int | None = None,
) -> AboutScope:
    """The facts that ARE about these entities, structurally.

    One name is the edges incident to that node. Two names is the edges whose
    two endpoints are those two nodes, in either direction, which is the same
    thing as "both names in the same fact" without going near the fact text.

    This exists because a caller who wanted it had no way to ask. The first
    customer to need "facts about this player" retrieved by resemblance and
    then filtered on the fact TEXT at four call sites, word-boundary matching
    names to drop facts that were real and well ranked and about somebody
    else. Resemblance cannot express identity: a query for a team returns a
    semantically close fact about a different team, and no amount of better
    ranking removes it, because the wrong fact genuinely does resemble the
    question.

    Exact, case-insensitive name matching, NOT substring and not embedding
    similarity. Substring is the bug being fixed here, since a short name is a
    substring of longer unrelated words. Embedding similarity would make the
    scoping its own retrieval problem with its own threshold to calibrate, and
    this system already has one threshold whose interval includes chance.

    Returns [] when a name resolves to no node, and the caller turns that into
    an empty answer rather than a nearest guess. That is the contract the
    customer asked for, in their words because an adjacent but wrong entity
    fact is "the same failure mode as hallucination, just laundered through a
    real fact instead of an invented one".
    """
    per_name: list[list[str]] = []
    for name in about:
        rows = conn.execute(
            """SELECT n.node_id::text
                  FROM public.graph_node n
                 WHERE n.group_id = %s
                   AND lower(n.name) = lower(%s)""",
            (group_id, name),
        ).fetchall()
        ids = [str(r[0]) for r in rows]
        if not ids:
            # One unresolvable name empties the whole answer, for both shapes:
            # a single name nobody has heard of has no facts, and a pair is a
            # claim about both ends. Which name failed is carried out, because
            # the caller's next move depends on it: a typo is fixed, an absence
            # is not.
            return AboutScope([], [name])
        per_name.append(ids)

    live = live_clause_sql("e", as_of, known_at)
    if len(per_name) == 1:
        rows = conn.execute(
            f"""SELECT e.edge_id::text
                  FROM public.graph_edge e
                 WHERE e.group_id = %s
                   AND {live}
                   AND (e.start_id::text = ANY(%s) OR e.end_id::text = ANY(%s))""",
            (group_id, per_name[0], per_name[0]),
        ).fetchall()
    else:
        first, second = per_name[0], per_name[1]
        rows = conn.execute(
            f"""SELECT e.edge_id::text
                  FROM public.graph_edge e
                 WHERE e.group_id = %s
                   AND {live}
                   AND ((e.start_id::text = ANY(%s) AND e.end_id::text = ANY(%s))
                     OR (e.start_id::text = ANY(%s) AND e.end_id::text = ANY(%s)))""",
            (group_id, first, second, second, first),
        ).fetchall()
    return AboutScope([str(r[0]) for r in rows], [])


def _lexical_any_candidates(
    conn, group_id: str, query: str, limit: int, use_bm25: bool | None = None,
    as_of: int | None = None, only: list[str] | None = None,
    known_at: int | None = None,
) -> list[str]:
    """Lexical retrieval that matches ANY salient term, ranked. Used by the
    prompt-time recall path; the main query path keeps AND semantics, which is
    correct for a deliberate query and is what v1a's retrieval was tested on."""
    terms = prompt_terms(query)
    if not terms:
        return []

    # BM25 when the scope has statistics worth ranking with, ts_rank when it
    # does not. Falling back rather than refusing, because a scope too small
    # or too freshly grown for corpus statistics still has to answer, and
    # ts_rank is what it has always answered with.
    if use_bm25 is None:
        use_bm25 = LEXICAL_BM25
    # Never for an as-of query, and not because it would be awkward to thread
    # the predicate through. The statistics BM25 ranks with - document
    # frequency, average length - describe the corpus as it is NOW. Ranking a
    # past moment by how rare a word became since is not a worse answer to the
    # question, it is an answer to a different one, and the whole point of an
    # as-of read is to see what the scope looked like then.
    #
    # Historical inverse document frequency would mean keeping a statistics
    # row per term per instant, which is a different feature with a different
    # cost. ts_rank has no corpus statistics at all, so it is unaffected by
    # this and is the honest ranker for a question about the past.
    if use_bm25 and as_of is None and known_at is None and bm25.usable(conn, group_id):
        return [
            edge_id
            for edge_id, _ in bm25.candidates(conn, group_id, terms, limit, only=only)
        ]
    tsquery, params = _any_term_tsquery(terms)
    live_sql = live_clause_sql("f", as_of, known_at)
    only_sql = "" if only is None else "AND f.edge_id::text = ANY(%s)"
    tail: list = [] if only is None else [[str(e) for e in only]]
    rows = conn.execute(
        f"""
        SELECT f.edge_id::text,
               ts_rank(to_tsvector('english', f.fact), {tsquery}) AS score
        FROM public.graph_edge f
        WHERE f.group_id = %s
          AND {live_sql}
          AND to_tsvector('english', f.fact) @@ {tsquery}
          {only_sql}
        -- Tie broken by id, arbitrary but fixed. ts_rank has no IDF and no
        -- length normalisation, so scores collapse onto a few values and
        -- exact ties at the cut are the common case, not the exception: on
        -- 324 real prompts the rank-3 and rank-4 scores were identical in 59%
        -- of them, and the hook injects three. Which fact a user sees was
        -- decided by Postgres scan order.
        --
        -- Third instance of the same defect class in this codebase - the
        -- traversal channel and the audit log had it too - and the same fix:
        -- not a better order, just a stated one, so a rerun scores the thing
        -- it scored last time.
        ORDER BY score DESC, f.edge_id
        LIMIT %s
        """,
        (*params, group_id, *params, *tail, limit),
    ).fetchall()
    return [edge_id for edge_id, score in rows if score > TS_RANK_FLOOR]


def _digest_candidates(
    conn, group_id: str, limit: int, as_of: int | None = None,
    known_at: int | None = None, only: list[str] | None = None,
) -> list[str]:
    """No query text to rank against: a digest is "catch me up," not "answer
    this," so it's the most recently valid active facts, chronological, not
    relevance-ranked. See the CEO plan's scope decision #2 (session-start
    context digest, opt-in, no auto-injection).

    t_valid is second-granularity, so two facts written within the same
    second tie on it; id(e) DESC breaks the tie deterministically by
    creation order (AGE assigns ids monotonically per label).

    `known_at` is threaded rather than refused, which the `about` parameter
    is not. The difference is that `about` needs a join this statement does
    not have, while transaction time is two columns on the row already being
    read. A digest that ignored it would answer "catch me up" with today's
    belief while the caller asked for an earlier one, and say nothing about
    the substitution.

    `only` narrows it to a set of edge ids, which is what makes this one
    statement serve two questions: "catch me up on this scope" and "everything
    about this entity, newest first". They differ in which facts, never in how
    they are ordered, so they are one query rather than two that could drift
    into two orders. The refusal to combine `about` with `digest` was written
    when this filter did not exist; it does now, and the two spellings return
    the same ids, which a test asserts."""
    # `graph_edge_live_idx` is (group_id, t_valid DESC) WHERE t_invalid IS
    # NULL, which is this query's ORDER BY and its predicate, so the current
    # case is an index scan that stops at LIMIT rather than a sort. A
    # `known_at` read adds a predicate that index does not carry, which is
    # what `graph_edge_tcreated_idx` is for.
    live = live_clause_sql("e", as_of, known_at)
    narrow = "" if only is None else "AND e.edge_id::text = ANY(%s)"
    params: list = [group_id]
    if only is not None:
        params.append([str(e) for e in only])
    params.append(limit)
    rows = conn.execute(
        f"""SELECT e.edge_id::text
              FROM public.graph_edge e
             WHERE e.group_id = %s
               AND {live}
               {narrow}
             ORDER BY e.t_valid DESC, e.edge_id DESC
             LIMIT %s""",
        tuple(params),
    ).fetchall()
    return [str(edge_id) for (edge_id,) in rows]


def _fetch_facts(conn, group_id: str, edge_ids: list[str]) -> dict[str, dict]:
    """Batch-fetch fact/confidence/causal_hint/provenance/agent_id/project for a
    set of edge ids via one Cypher UNWIND query, not N+1 lookups.

    `agent_id` is returned because `record_recall_save` asks the caller for
    `written_by`, and until 2026-08-28 the only documented source for that value
    was "visible on every query_memory result as agent_id" - a field this
    function did not return. An agent following the instruction found nothing
    and had to guess or skip, which is one of three reasons the v1a cross-tool
    criterion had never once been satisfied. It has been on the edge and indexed
    (`fact_group_agent_idx`) since migration 0003; only the read path was
    missing."""
    if not edge_ids:
        return {}
    rows = conn.execute(
        # Scoped, although every caller already derives its id list from a
        # scoped query. This is the final hydration step for query_memory,
        # trace_cause, judge and the eval pool, so it is the one read where a
        # wrong id list becomes another tenant's fact text verbatim - and the
        # predicate costs nothing, because `graph_edge_start_idx` leads with
        # group_id. Defence in depth at the last door rather than trust in
        # four callers.
        """SELECT e.edge_id::text, e.fact, e.confidence, e.causal_hint,
                  e.provenance, e.agent_id, e.project
             FROM public.graph_edge e
            WHERE e.group_id = %s
              AND e.edge_id = ANY(%s::text[]::bigint[])""",
        (group_id, [str(i) for i in edge_ids]),
    ).fetchall()
    # No `_agtype_str` here any more. These are text and jsonb columns, so
    # psycopg hands back str and dict directly; the decoder existed only to
    # strip the quotes agtype wraps a string in, and 0039 notes it had already
    # drifted into four copies.
    return {
        str(edge_id): {
            "fact_id": str(edge_id),
            "fact": fact,
            "confidence": confidence,
            "causal_hint": causal_hint,
            "provenance": _provenance(provenance, agent_id, project),
        }
        for edge_id, fact, confidence, causal_hint, provenance, agent_id, project in rows
    }


#: How many retired values `include_superseded` hangs off one fact, newest
#: first. A value revised weekly for two years is a hundred rows on every
#: read of one fact, and the caller asked a question, not for the log;
#: `superseded_omitted` says how many older ones were left out, and
#: `get_audit_log` has all of them.
MAX_SUPERSEDED = 20


def _attach_superseded(conn, group_id: str, facts: list[dict]) -> None:
    """Hang each returned fact's retired predecessors off it, in place.

    Only for a relation this scope declared single-valued
    (`graph/cardinality.py`), because only there is "the value this replaced"
    a defined thing: every other fact of the same (source, relation) that has
    since been retired, whatever its target. For an undeclared relation two
    facts with different targets are two facts, neither the other's history,
    and nothing is attached.

    Through aliases (`graph/relation_alias.py`): the declaration is read on
    the slot's canonical name, and a retired value under any name of the
    slot is history of a live one under any other.

    Each entry carries `retired_at`, the instant the value stopped being
    true (`t_invalid`, unix seconds like `as_of`), and `retired_on`, the same
    instant as a UTC date for a caller that is going to show it to somebody.
    Newest retirement first.

    Only onto a fact that is itself live. This runs on current-time answers
    alone - `_validate` refuses the combination with `as_of` and `known_at` -
    and the predicate is repeated in the statement so that stays true of the
    SQL and not only of its one caller.

    A key is added only to a fact that has history. A fact with none looks
    exactly as it does without the flag.
    """
    if not facts:
        return
    rows = conn.execute(
        """SELECT e.edge_id::text, f.edge_id::text, f.fact, t.name,
                  f.t_valid, f.t_invalid
             FROM public.graph_edge e
             LEFT JOIN public.relation_alias ea
               ON ea.group_id = e.group_id AND ea.alias = e.relation_type
             JOIN public.relation_cardinality rc
               ON rc.group_id = e.group_id
              AND rc.relation_type = COALESCE(ea.canonical, e.relation_type)
              AND rc.cardinality = 'single'
             JOIN public.graph_edge f
               ON f.group_id = e.group_id
              AND f.start_id = e.start_id
              AND f.t_invalid IS NOT NULL
              AND f.edge_id <> e.edge_id
              AND (f.relation_type = rc.relation_type
                   OR f.relation_type IN (
                          SELECT fa.alias FROM public.relation_alias fa
                           WHERE fa.group_id = e.group_id
                             AND fa.canonical = rc.relation_type))
             JOIN public.graph_node t ON t.node_id = f.end_id
            WHERE e.group_id = %s
              AND e.edge_id = ANY(%s::text[]::bigint[])
              AND e.t_invalid IS NULL
            ORDER BY e.edge_id, f.t_invalid DESC, f.edge_id DESC""",
        (group_id, [f["fact_id"] for f in facts]),
    ).fetchall()
    history: dict[str, list[dict]] = {}
    for current_id, old_id, text, value, t_valid, t_invalid in rows:
        history.setdefault(current_id, []).append({
            "fact_id": old_id,
            "fact": text,
            "value": value,
            "valid_from": int(t_valid),
            "retired_at": int(t_invalid),
            "retired_on": datetime.fromtimestamp(
                int(t_invalid), tz=UTC
            ).date().isoformat(),
        })
    for fact in facts:
        retired = history.get(fact["fact_id"])
        if not retired:
            continue
        fact["superseded"] = retired[:MAX_SUPERSEDED]
        if len(retired) > MAX_SUPERSEDED:
            fact["superseded_omitted"] = len(retired) - MAX_SUPERSEDED


def _provenance(raw, agent_id, project) -> dict | None:
    """Attribution belongs inside `provenance` rather than beside it: session and
    episode already live there, and a caller asking "where did this come from?"
    should find every part of the answer in one place."""
    # `graph_edge.provenance` is jsonb, so psycopg has already decoded it to a
    # dict. The old form was `json.loads(str(raw))`, which was right for an
    # agtype string and raises on a dict - the same decode appears in three
    # other modules and each will need this when it moves.
    if raw is None:
        out: dict = {}
    elif isinstance(raw, dict):
        out = dict(raw)
    elif isinstance(raw, str):
        out = json.loads(raw)
    else:
        out = json.loads(str(raw))
    if not isinstance(out, dict):
        out = {"episode": out}
    out["agent_id"] = agent_id
    out["project"] = project
    return out


def _missing_similarity(
    conn, group_id: str, embedding: list[float], edge_ids: list[str]
) -> dict[str, float]:
    """Cosine for facts the vector channel never scored.

    The lexical channel computes no similarity, so a fact only it found
    arrived with score null. That is an implementation detail - which channel
    happened to retrieve it - leaking into a field callers read as relevance.

    Fixed by computing the number instead of omitting it. At most top_k rows,
    by primary key, with the query embedding already in hand.
    """
    if not edge_ids:
        return {}
    rows = conn.execute(
        """SELECT fe.edge_id::text, -(fe.embedding <#> %s::vector)
             FROM public.fact_embedding fe
            WHERE fe.group_id = %s
              AND fe.edge_id = ANY(SELECT unnest(%s::text[])::bigint)""",
        (embedding, group_id, list(edge_ids)),
    ).fetchall()
    return {str(edge_id): float(score) for edge_id, score in rows}


def _annotate(
    facts: list[dict], similarity: dict[str, float],
    vector_ids: set[str], lexical_ids: set[str], graph_ids: set[str],
    path_ids: set[str] | None = None,
    ppr_ids: set[str] | None = None,
) -> None:
    """Say why each fact is in the answer, in place.

    rank        position in this answer, 1 first. THIS is the ordering to
                trust and the one to truncate by. It is the fused result of
                every channel, which is the system's whole opinion; score is
                one input to it, and re-sorting by a single input discards
                the fusion.
    score       cosine similarity to the query. Present on every fact of
                every answer the MCP surface can ask for, and it means the
                same thing for every fact whatever channel found it.
                Diagnostic, NOT a correctness gate: a fact found by exact
                keyword match can be the right answer at a low semantic
                score.

                Absent in exactly one place, and not one a tool caller can
                reach: the UserPromptSubmit hook runs lexical_only in a fresh
                process precisely to avoid a 6.2 second model load, so there
                is no embedding to compare against and no honest number to
                give. Omitted rather than faked.
    matched     which channels found it, as information rather than quality.
                `vector`, `lexical`, `graph` for a fact the one hop expansion
                reached, `path` for a fact lying on a chain between two
                entities the query named, and `ppr` for a fact either of
                whose entities sits near a named entity in the graph. Those
                ADD candidates the content
                channels did not return, so leaving one out of this list did
                not mean an empty `matched` - it meant the loop below skipped
                the fact entirely, and it came back with no rank, no score and
                no matched at all. Salience appends a list too, but it is a
                permutation of what the content channels found and can reorder
                an answer without adding to one, so it is not a channel in this
                sense and is deliberately absent.

                `path` is worth reading as evidence rather than as a score: it
                says this fact is one link of a chain the retriever assembled,
                and a caller showing its work can say which two things the
                chain joined.

    The null that used to appear here caused real harm and the shape of it is
    worth keeping. score was omitted for lexical-only facts, a customer sorted
    by score with nulls last, and every fact full text search had found went
    to the back of the list - where a character budget truncated it and the
    model filled the gap by inventing something. The fact it dropped was
    correct and was in the store.

    Their own calibration says why that is backwards. Over ten questions with
    every fact judged against every question: lexical-only scored R@3 0.640
    against vector-only's 0.460, and beat the fused ranking outright on two of
    the ten. The channel that was being demoted has the better recall.

    Absent on a digest too, which ranks nothing against nothing.
    """
    for position, fact in enumerate(facts, start=1):
        edge_id = fact["fact_id"]
        matched = [
            name for name, ids in (
                ("vector", vector_ids), ("lexical", lexical_ids), ("graph", graph_ids),
                ("path", path_ids or set()), ("ppr", ppr_ids or set()),
            )
            if edge_id in ids
        ]
        if not matched:
            continue
        fact["rank"] = position
        if edge_id in similarity:
            fact["score"] = round(similarity[edge_id], 4)
        fact["matched"] = matched


# Reading does not record a read. `trial/reads.record` is the caller's job,
# because the caller is the only thing that knows whether facts were DELIVERED
# to an agent: the eval harness and the benchmark backends call this function
# thousands of times and must not fill the delivery log with their own traffic.
#
# The two callers that do deliver are echo_memory/server.py and the hosted
# service's echo_cloud/tools.py. The hosted one imported this function
# directly for months and recorded nothing, so every customer read was
# unaccounted for while the self hosted edition logged all of them. If a third
# read surface appears, it belongs on that list and in `reads.KINDS`.
def query_memory(
    conn, group_id: str, query: str | None, top_k: int, embedder,
    digest: bool = False, lexical_only: bool = False,
    *, use_mmr: bool = False, floor: float | None = None, vector_only: bool = False,
    rrf_k: int | None = None, graph_hops: int | None = None,
    rerank: bool | None = None,
    expansion_weight: float | None = None, expansion: str | None = None,
    expand_sessions: bool | None = None,
    lexical_bm25: bool | None = None, route_expansion: bool | None = None,
    as_of: int | None = None, known_at: int | None = None,
    use_salience: bool | None = None,
    about: list[str] | None = None,
    trust: bool | None = None, lessons: bool | None = None,
    use_paths: bool | None = None, path_weight: float | None = None,
    path_depth: int | None = None,
    use_ppr: bool | None = None, ppr_weight: float | None = None,
    ppr_alpha: float | None = None,
    include_superseded: bool = False,
) -> dict:
    """top_k has no default here: DEFAULT_TOP_K=10 is applied at the MCP tool
    schema layer (PR5), which is the natural place to declare it, rather
    than baking a default into every internal caller of this function.

    digest=True ignores query (may be None) and returns the most recently
    valid active facts instead of ranking against a query string: an opt-in
    "catch me up" convenience for session start, explicitly invoked, never
    auto-triggered (see the CEO plan's scope decision #2).

    lexical_bm25 chooses how the lexical channel ranks: BM25 over per scope
    corpus statistics, or ts_rank. None means the ECHO_MEMORY_LEXICAL_BM25
    default. It is a keyword here for the same reason the others are - so the
    harness can score it against what it replaces, rather than it shipping on
    a plausible story.

    use_mmr, floor, vector_only and rrf_k exist so the eval harness can ablate
    one change at a time and show which actually helped. Keyword only, and
    defaulting to the shipping behaviour, so no caller gets a different answer
    by accident. Nothing in the MCP surface exposes them - a knob the calling
    agent can turn is a knob that ends up load-bearing.

    What the eval said about each of them, over 219 cases on the author's
    store, is recorded where each is implemented. In short: the ANY-term
    lexical channel is the one clear win (MRR 0.571 vector-only to 0.605
    hybrid), the adaptive floor is quality-neutral and cuts tokens ~5%, MMR
    made things worse and is off, and rrf_k really is low-leverage - 0.606 to
    0.613 across k from 5 to 100.

    lexical_only=True drops the vector signal and ranks on Postgres full-text
    search alone. It exists for one caller: the UserPromptSubmit hook, which
    runs in a fresh process on every prompt and therefore cannot afford to load
    the embedding model - measured at 6.2 seconds of cold start (see
    cli/benchmark.py). FTS needs no model, so that path costs milliseconds.

    The tradeoff is real and worth stating: lexical matching finds facts that
    share words with the prompt and misses ones that only share meaning, which
    is exactly what the vector signal is for. Recall here is deliberately worse
    than a full query_memory call. It is the difference between some relevant
    memory arriving automatically and none arriving at all, not between good
    retrieval and bad."""
    start = time.perf_counter()
    try:
        _validate(
            query, top_k, digest, as_of, about,
            known_at=known_at, lexical_only=lexical_only,
            include_superseded=include_superseded,
        )
    except ValidationError as e:
        log_query_memory(
            _logger, group_id, 0, 0, 0, (time.perf_counter() - start) * 1000, error=str(e)
        )
        return {"error": str(e)}

    # Resolved before any channel runs, so an unresolvable entity costs one
    # indexed lookup rather than an embedding call and two ranked queries.
    only: list[str] | None = None
    if about is not None:
        scope = _about_edge_ids(
            conn, group_id, list(about), as_of=as_of, known_at=known_at
        )
        only = scope.edge_ids
        if not only:
            log_query_memory(
                _logger, group_id, 0, 0, 0, (time.perf_counter() - start) * 1000
            )
            empty: dict = {"facts": [], "about": list(about), "scoped": True}
            # Two different facts about the store, said apart. An empty list
            # used to mean both, so a caller could not tell a misspelled name
            # from a customer nobody has written anything about, and those are
            # opposite instructions about what to do next. trace_cause has
            # always distinguished them; this now does too.
            if scope.unresolved:
                empty["note"] = (
                    "no entity in this scope is named "
                    + ", ".join(repr(n) for n in scope.unresolved)
                    + ". Names match exactly, ignoring case."
                )
            else:
                empty["note"] = (
                    "every name resolves, and no live fact is recorded about "
                    + ("them together" if len(about) > 1 else "it")
                    + "."
                )
            return empty

    similarity: dict[str, float] = {}
    query_embedding: list[float] | None = None
    # Empty on every path but a hop that actually ran, which keeps a digest
    # annotating nothing - see _annotate. Declared here rather than beside the
    # channel for the same reason graph_ids is: _annotate runs on the digest
    # and lexical_only paths too, where neither channel exists.
    graph_ids: list[str] = []
    path_ids: list[str] = []
    ppr_ids: list[str] = []
    listing = _listing(query, digest, about)
    if digest or listing:
        # One statement for both. A digest is the scope's recent facts; a
        # listing is one entity's, which is the same question with `only` set.
        ranked_ids = _digest_candidates(
            conn, group_id, top_k, as_of=as_of, known_at=known_at, only=only
        )
        vector_ids, lexical_ids = [], []
    elif lexical_only:
        vector_ids = []
        lexical_ids = _lexical_any_candidates(
            conn, group_id, query, LIST_DEPTH, use_bm25=lexical_bm25, as_of=as_of,
            known_at=known_at,
            only=only,
        )
        ranked_ids = lexical_ids[:top_k]
    else:
        embedding = query_embedding = embedder.embed(query)
        vector_ids = _vector_candidates(
            conn, group_id, embedding, LIST_DEPTH, floor=floor, scores=similarity,
            as_of=as_of, only=only, known_at=known_at,
        )
        # ANY-term, not websearch_to_tsquery's implicit AND.
        #
        # The AND form requires every non-stopword term of the query to appear
        # in the fact. "deploy branch policy" against a fact about the deploy
        # branch matches nothing, because "policy" is absent. Measured on six
        # realistic questions against twenty real facts, exactly one returned
        # anything - so RRF was fusing a populated vector list with an empty
        # lexical one and reproducing the vector ordering exactly. That is also
        # why k=60 and LIST_DEPTH=50 read as low-leverage: they have never had
        # two lists to fuse.
        #
        # This function already existed for the hook path, thirty lines above,
        # where the same behaviour had been found and worked around. The tool
        # path kept the version that does not work, and the pair looked
        # deliberate.
        lexical_ids = [] if vector_only else _lexical_any_candidates(
            conn, group_id, query, LIST_DEPTH, use_bm25=lexical_bm25, as_of=as_of,
            known_at=known_at,
            only=only,
        )
        k = rrf_k if rrf_k is not None else RRF_K
        content = reciprocal_rank_fusion([vector_ids, lexical_ids], k=k)
        lists = [vector_ids, lexical_ids]
        weights: list[float] | None = None

        def expand_with(
            candidates: list[str], weight: float | None = None
        ) -> None:
            """Add an expansion list, at the expansion weight if one is set.

            A function because there are five callers now and the first
            version built `weights` inside the graph hop's branch, so a
            session expansion with no hop left it None and the weight silently
            did nothing. The two ablation rows printed identical numbers,
            which is what caught it: a weighted and an unweighted
            configuration that agree to three decimals are not two
            configurations.

            `weight` overrides the expansion weight for one channel. The path
            channel has its own, because it is not the graph hop discounted:
            it is a different question with a different measurement, and one
            knob moving both would make the ablation unable to name which.
            """
            nonlocal weights
            lists.append(candidates)
            w = expansion_weight if weight is None else weight
            if w is None and weights is None:
                return
            if weights is None:
                # Everything already in `lists` is a content channel and keeps
                # full weight; only expansions are discounted.
                weights = [1.0] * (len(lists) - 1)
            # A channel with no weight of its own is not discounted, and must
            # still occupy its slot: a short weight vector pairs every later
            # channel with the wrong number.
            weights.append(1.0 if w is None else w)
        # Routed, not configured. graph_hops=None asks the router; an explicit
        # 0 or 1 overrides it, which is what the harness needs to score the
        # router against always-on and always-off.
        hops = graph_hops
        if hops is None:
            routing = ROUTE_EXPANSION if route_expansion is None else route_expansion
            hops = 1 if routing and needs_expansion(conn, group_id, query) else 0
        if hops:
            # Seeded from the two content channels fused, so the expansion
            # follows what the query actually matched rather than whatever the
            # vector list alone happened to put first.
            #
            # That also means this list is NOT independent of the other two,
            # and reciprocal rank fusion is happiest when its inputs are.
            # Everything here is derived from the content channels' own top
            # results, so a fact both retrieves and neighbours gets counted
            # twice.
            #
            # Measured properly on 2026-09-22, once the hop stopped costing 58
            # seconds and a full ablation became something anybody would run.
            # It is not a wash and it is not close:
            #
            #   shape           shipping   + hop   dMRR      95% CI
            #   entity_pair        0.641   0.499   -0.142   [-0.182, -0.104]
            #   entity_single      0.690   0.591   -0.099   [-0.135, -0.062]
            #   prose              0.974   0.849   -0.125   [-0.158, -0.094]
            #   multihop           0.196   0.200   +0.003   [-0.022, +0.028]
            #
            # So it stays off by default, and now for a reason rather than a
            # suspicion. On questions one fact answers, neighbours of that fact
            # dilute the ranking: three intervals clear of zero, in the same
            # direction, is not noise.
            #
            # What it does buy is on the shape it was built for, and it is not
            # in MRR: multihop recall@10 rises 0.635 to 0.769. It finds the
            # second fact and ranks it badly. That is a real result and the
            # reason this code is kept rather than deleted, but it is an
            # argument for turning the hop on per question, once something can
            # tell a multi hop question from a single hop one, rather than for
            # turning it on for everybody.
            seeds = sorted(content, key=content.get, reverse=True)[:GRAPH_SEEDS]
            # Which hop, chosen here rather than inside the walk, so the two
            # stay separately measurable and the ablation can name one.
            walking = expansion or EXPANSION
            if walking not in EXPANSIONS:
                raise ValueError(
                    f"expansion={walking!r} is not one of {list(EXPANSIONS)}"
                )
            if walking == EXPANSION_AUTHORED:
                neighbours = authored.candidates(
                    conn, group_id, seeds, LIST_DEPTH, as_of=as_of, known_at=known_at
                )
            else:
                neighbours = _graph_candidates(
                    conn, group_id, seeds, LIST_DEPTH, as_of=as_of, known_at=known_at
                )
            # Filtered here rather than in the traversal SQL. The hop walks
            # OUTWARD from what the content channels found, so unfiltered it
            # would put facts about other entities back into a scoped answer,
            # which is the whole failure this parameter removes. Restricting
            # the walk's own query instead would also stop it crossing the
            # scoped entity to reach a second fact about it, and this way is
            # the same result for a set that is already at most LIST_DEPTH.
            if only is not None:
                allowed = set(only)
                neighbours = [e for e in neighbours if e in allowed]
            graph_ids = neighbours
            # What a neighbour's top slot is worth against a match's top
            # slot. 1.0 means the same, which is plain RRF and what the two
            # failed attempts above both used. See fusion.py: the hypothesis
            # this exists to test is that expansion failed because of the
            # fusion rather than because of the walk, since the walk demonstrably
            # finds the second fact - multihop recall@10 0.635 to 0.769 - and
            # only ranks it badly.
            expand_with(neighbours)
        # The rest of the conversation the best results came from. Separate
        # from the graph hop because it answers a different failure: the hop
        # looks for a second fact about the same ENTITY, this looks for the
        # turn next to one that matched. On BEAM the second failure is far
        # the larger - session@10 0.945 against hit@10 0.621 - and it is
        # concentrated in the abilities where the question does not quote
        # what it asks about.
        sessions_on = EXPAND_SESSIONS if expand_sessions is None else expand_sessions
        if sessions_on:
            seeds = sorted(content, key=content.get, reverse=True)[:SESSION_SEEDS]
            members = _session_candidates(
                conn, group_id, seeds, LIST_DEPTH, as_of=as_of, known_at=known_at
            )
            if only is not None:
                allowed = set(only)
                members = [e for e in members if e in allowed]
            expand_with(members)

        # The chain between two entities the query named, as its own list.
        #
        # Deliberately NOT gated on `hops`. The hop and this answer different
        # questions and failed differently, so wiring one behind the other
        # would make the ablation unable to name which of them moved a number.
        #
        # It is its own router and costs one indexed node lookup to decline: a
        # query that names fewer than two entities in this scope returns []
        # before any traversal, which is every query of the three shapes where
        # expansion measured as harmful.
        walking_paths = USE_PATHS if use_paths is None else use_paths
        if walking_paths:
            path_ids = paths.candidates(
                conn, group_id, query, LIST_DEPTH, as_of=as_of,
                max_depth=path_depth if path_depth is not None else PATH_DEPTH,
                known_at=known_at,
            )
            # Same scoping as the hop, and for the same reason: the walk goes
            # outward from entities the query named, so an `about` filtered
            # answer must not get facts about other entities back through it.
            if only is not None:
                allowed = set(only)
                path_ids = [e for e in path_ids if e in allowed]
            if path_ids:
                expand_with(
                    path_ids,
                    weight=path_weight if path_weight is not None else 1.0,
                )
        # Facts near the entities this query named, ranked by Personalised
        # PageRank. The associative case the path channel above declines by
        # construction: it needs two named entities, this needs one, which
        # is `entity_single`. Its own flag and its own weight for the same
        # reason the path channel has its own: one knob moving two channels
        # would make the ablation unable to name which of them moved a
        # number. Off by default until it measures positive against the
        # hop's -0.099 on that shape; see retrieval/ppr.py.
        walking_ppr = USE_PPR if use_ppr is None else use_ppr
        if walking_ppr:
            ppr_ids = ppr.candidates(
                conn, group_id, query, LIST_DEPTH, as_of=as_of,
                known_at=known_at,
                alpha=ppr_alpha if ppr_alpha is not None else ppr.DEFAULT_ALPHA,
            )
            # Same scoping as the hop and the path channel, for the same
            # reason: an `about` filtered answer must not get facts about
            # other entities back through a walk outward from a seed.
            if only is not None:
                allowed = set(only)
                ppr_ids = [e for e in ppr_ids if e in allowed]
            ppr_w = ppr_weight if ppr_weight is not None else 1.0
            if ppr_ids and ppr_w != 0.0:
                expand_with(ppr_ids, weight=ppr_w)
            elif ppr_ids:
                # Weight zero drops the list in the fusion (see fusion.py),
                # so the channel contributed nothing and must not be
                # credited in `matched` either.
                ppr_ids = []
        # Salience last, over the candidates the content channels found, so
        # it can reorder an answer but never add to one. It is a prior on
        # facts, not a signal about this query, so it is discounted like an
        # expansion rather than trusted like a content channel.
        salient = USE_SALIENCE if use_salience is None else use_salience
        if salient:
            by_content = sorted(content, key=content.get, reverse=True)
            expand_with(salience.rank(conn, group_id, by_content))
        # Trust and lessons, last and in that order, over the candidates the
        # content channels already found. Same restraint as salience: they
        # reorder an answer and can never add to one. A fact nothing scored
        # arriving with a top slot worth 1/(k+1) is the single mechanism behind
        # three failed experiments, and a trust state is no more a signal about
        # this query than a recall count is.
        trusting = TRUST_RETRIEVAL if trust is None else trust
        lessoning = LESSON_CHANNEL if lessons is None else lessons
        advisory = []
        if trusting and (verify := _trust()) is not None:
            advisory.append(verify.ranked(conn, group_id, sorted(content, key=content.get, reverse=True)))
        if lessoning and (lesson_mod := _lessons()) is not None:
            advisory.append(lesson_mod.for_query(conn, group_id, sorted(content, key=content.get, reverse=True)))
        for extra in advisory:
            expand_with(extra)
        # Passed only when something is actually weighted. An all-1.0 weight
        # vector is arithmetically identical to None, but passing it always
        # would mean every existing measurement ran down a different branch
        # than the one it was taken on.
        if weights is not None and not any(w != 1.0 for w in weights):
            weights = None
        fused = (
            reciprocal_rank_fusion(lists, k=k, weights=weights)
            if (hops or salient or sessions_on or advisory or path_ids or ppr_ids)
            else content
        )
        by_score = sorted(fused, key=fused.get, reverse=True)

        # Suppression is the one authoritative thing a trust state does, and it
        # happens BEFORE truncation rather than after. A rejected fact filtered
        # out of the final ten would have already cost a real fact its slot,
        # which is a quietly thinner answer - the failure nobody notices.
        if trusting and (verify := _trust()) is not None:
            gone = verify.suppressed(conn, group_id, by_score)
            if gone:
                by_score = [e for e in by_score if e not in gone]

        # Reciprocal rank fusion sees rank POSITION and nothing else. That is
        # its virtue - it needs no comparable scores - and it is the single
        # mechanism behind three failed experiments: the graph hop (-0.142 MRR
        # on entity_pair), routing it per query (-0.0002 on the shape it was
        # built for), and session expansion (-0.107 hit@10 on BEAM 100K). Each
        # added a list, each list was ordered by something that was not the
        # query, and each spent a top slot worth 1/(k+1) on a fact nothing had
        # scored.
        #
        # So look at the content once more at the end. The fusion decides
        # which candidates are in play, which is what it is good at, and
        # cosine to the query decides their order, which it cannot do at all.
        # Cheap: the embeddings are already stored and already indexed, and
        # this scores at most LIST_DEPTH of them.
        reranking = RERANK if rerank is None else rerank
        if reranking and query_embedding is not None and by_score:
            pool = by_score[:LIST_DEPTH]
            scored = _missing_similarity(conn, group_id, query_embedding, pool)
            # A candidate the vector channel already scored keeps that score;
            # one only the lexical channel or an expansion found gets the
            # number computed here. Ties fall back to the fused order rather
            # than to an arbitrary one, so a rerun ranks the same.
            order = {edge_id: i for i, edge_id in enumerate(pool)}
            by_score = sorted(
                pool,
                key=lambda e: (-(similarity.get(e, scored.get(e, 0.0))), order[e]),
            ) + by_score[LIST_DEPTH:]
        # Diversify before truncating, not after: the point is to choose which
        # top_k, and slicing first throws away the candidates MMR would swap in.
        ranked_ids = (
            _mmr_select(conn, group_id, by_score[:LIST_DEPTH], top_k)
            if use_mmr else by_score[:top_k]
        )

    facts_by_id = _fetch_facts(conn, group_id, ranked_ids)
    facts = [facts_by_id[edge_id] for edge_id in ranked_ids if edge_id in facts_by_id]
    # Score whatever the vector channel did not, so every returned fact has
    # one. Only on the query path: a digest ranks nothing and has no query to
    # be similar to.
    if query_embedding is not None:
        unscored = [f["fact_id"] for f in facts if f["fact_id"] not in similarity]
        similarity.update(
            _missing_similarity(conn, group_id, query_embedding, unscored)
        )
    _annotate(
        facts, similarity, set(vector_ids), set(lexical_ids), set(graph_ids),
        set(path_ids), set(ppr_ids),
    )
    # After ranking and never part of it. The retired values ride on the
    # fact that replaced them; they are not candidates, take no slot in
    # top_k, and cannot push a live fact out of the answer. Off unless asked
    # for, and then one statement over at most top_k ids.
    if include_superseded:
        _attach_superseded(conn, group_id, facts)

    log_query_memory(
        _logger,
        group_id,
        len(vector_ids),
        len(lexical_ids),
        len(facts),
        (time.perf_counter() - start) * 1000,
    )
    result: dict = {"facts": facts}
    if digest or listing:
        # Said rather than implied. Nothing was ranked, so there is no score
        # and the list order is the whole of the answer's opinion; a caller
        # that does not know the order is defined has to assume it is not.
        result["ordered_by"] = "recency"
    if about is not None:
        result["about"] = list(about)
        result["scoped"] = True

    # An as_of answer is a claim about what was believed at a past moment, and
    # erasure makes that claim incomplete without saying so. Reported rather
    # than hidden: the whole reason to have bi-temporality is that a reader can
    # trust it, and a silently thinner past is worse than a smaller one that
    # admits it. Absent when nothing was erased, so the common response shape
    # does not change.
    excluded = erasure.excluded_after(conn, group_id, as_of)
    if excluded is not None:
        result["excluded_by_erasure"] = excluded
    return result
