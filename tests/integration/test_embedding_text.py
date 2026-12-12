"""What text gets embedded for a fact, and re-embedding when that changes.

The entity names are structure the store already has and never put into the
vector, while the question an agent asks is entity-shaped. Measured over 219
cases, by query shape:

    query names both entities   MRR 0.604 -> 0.776
    query names one entity      MRR 0.579 -> 0.659
    query names neither         MRR 0.976 -> 0.959

The middle row is the honest one. The first is the eval's own query shape and
therefore its most flattering - the query is literally a substring of the
embedded text. The third is the cost.

A fact written before this change carries a vector of the fact alone. Mixed
conventions do not error; they quietly rank worse than either would alone,
which is why `reindex` exists and why these tests check it is complete and
idempotent rather than merely that it runs.
"""

from __future__ import annotations

from fake_embedder import REFERENCE, VectorEmbedder

from echo_memory.cli.reindex import facts_needing_embedding, reindex, render
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import embedding_text, write_episode

GROUP = "user:ayush:shared"
FACT = "deploys only from the release branch, never main"


def test_the_entity_names_are_embedded_with_the_fact():
    assert embedding_text("Acme", "release branch", FACT) == (
        f"Acme release branch. {FACT}"
    )


def test_a_fact_with_no_entity_names_is_embedded_alone():
    """Never produce a leading ". " on a fact whose endpoints are unknown - it
    would embed punctuation as if it were content."""
    assert embedding_text("", "", FACT) == FACT
    assert embedding_text("Acme", "", FACT) == FACT


class _Recording(VectorEmbedder):
    """Captures what it was asked to embed, which is the thing under test."""

    def __init__(self, vectors):
        super().__init__(vectors)
        self.seen: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.seen.append(text)
        return super().embed(text)


def _embedder():
    return _Recording({
        "Acme": REFERENCE, "release branch": REFERENCE, FACT: REFERENCE,
        f"Acme release branch. {FACT}": REFERENCE,
    })


def _write(conn, embedder):
    return write_episode(
        conn, GROUP, "s1",
        [{"name": "Acme", "type": "company"},
         {"name": "release branch", "type": "policy"}],
        [{"source": "Acme", "target": "release branch",
          "relation_type": "deploys_from", "fact": FACT, "confidence": "extracted"}],
        {"Acme": {"resolved_to": "new"}, "release branch": {"resolved_to": "new"}},
        embedder, agent_id="claude-code",
    )


def test_the_write_path_embeds_the_names_too(migrated_db):
    embedder = _embedder()
    with connect(migrated_db) as conn:
        assert _write(conn, embedder).get("edges_created")

    assert f"Acme release branch. {FACT}" in embedder.seen, (
        f"the fact was embedded without its entity names: {embedder.seen}"
    )


def test_reindex_covers_every_active_fact(migrated_db):
    with connect(migrated_db) as conn:
        _write(conn, _embedder())
        assert len(facts_needing_embedding(conn, [GROUP])) == 1

        result = reindex(conn, [GROUP], _embedder())

    assert result["facts"] == 1
    assert result["updated"] == 1
    # `segments` lists the scopes whose Echo Index segment was rebuilt, which
    # a re-embed has to do itself: it moves no validity column, so the
    # staleness delta reads zero drift and would never rebuild on its own.
    # Which scopes have a segment depends on what else ran, so assert the
    # key's presence and type rather than its contents.
    assert isinstance(result["segments"], list)


def test_reindex_is_idempotent(migrated_db):
    """Safe to re-run after an interrupted pass, which is the whole reason it
    updates in place rather than rebuilding."""
    with connect(migrated_db) as conn:
        _write(conn, _embedder())
        first = reindex(conn, [GROUP], _embedder())
        vector_after_first = conn.execute(
            "SELECT embedding FROM public.fact_embedding"
        ).fetchone()[0]

        second = reindex(conn, [GROUP], _embedder())
        vector_after_second = conn.execute(
            "SELECT embedding FROM public.fact_embedding"
        ).fetchone()[0]

    assert first == second
    # pgvector hands back a Vector, which is not iterable; to_list() is the API.
    assert vector_after_first.to_list() == vector_after_second.to_list()


def test_reindex_reports_an_empty_scope_rather_than_claiming_work(migrated_db):
    with connect(migrated_db) as conn:
        assert "nothing to reindex" in render(reindex(conn, [GROUP], _embedder()))


def test_reindex_embeds_in_batches_but_writes_one_at_a_time(migrated_db):
    """Both halves matter. Batching is the whole saving - 290 facts cost 2059.8
    ms one call per text and 437.8 ms batched - and writing individually is
    what keeps an interrupted run partly reindexed rather than fully embedded
    and not written, which is the property this command exists to have."""
    from echo_memory.cli.reindex import BATCH, reindex

    class _Batching(VectorEmbedder):
        def __init__(self, vectors):
            super().__init__(vectors)
            self.batches: list[int] = []

        def embed_many(self, texts):
            self.batches.append(len(texts))
            return super().embed_many(texts)

    with connect(migrated_db) as conn:
        embedder = _Batching({
            "Acme": REFERENCE, "release branch": REFERENCE, FACT: REFERENCE,
            f"Acme release branch. {FACT}": REFERENCE,
        })
        _write(conn, embedder)
        embedder.batches.clear()

        result = reindex(conn, [GROUP], embedder)

    assert result["updated"] == result["facts"] >= 1
    assert embedder.batches, "reindex embedded one text at a time"
    assert all(size <= BATCH for size in embedder.batches)


def test_reindex_reports_progress_against_what_it_has_written(migrated_db):
    """Progress used to count loop iterations every 25th time round. It now
    counts rows actually updated, so a caller is never told about work that
    has been embedded but not yet committed."""
    from echo_memory.cli.reindex import reindex

    seen: list[tuple[int, int]] = []
    with connect(migrated_db) as conn:
        embedder = _embedder()
        _write(conn, embedder)

        result = reindex(conn, [GROUP], embedder, progress=lambda done, total: seen.append((done, total)))

    assert seen, "no progress was reported"
    assert seen[-1] == (result["updated"], result["facts"])
    assert all(done <= total for done, total in seen)


def test_an_episode_embeds_in_batches_not_one_text_at_a_time(migrated_db):
    """The 21 texts a six-fact episode needs cost 90.5 ms one call each and
    7.9 ms batched, a quarter of a 330 ms write. This was measured as worthless
    once and it was not: that reading came from code where a single unindexed
    edge lookup was 93% of a write, and the saving vanished into the noise
    beside it.

    Two batches, not one, and the split is the data dependency rather than an
    implementation detail: resolution needs the entity names before it can say
    which mentions are ambiguous, and a fact touching an ambiguous mention is
    deferred and never embedded at all."""

    class _Counting(VectorEmbedder):
        def __init__(self, vectors):
            super().__init__(vectors)
            self.singles = 0
            self.batches: list[int] = []

        def embed(self, text):
            self.singles += 1
            return super().embed(text)

        def embed_many(self, texts):
            self.batches.append(len(texts))
            return [VectorEmbedder.embed(self, t) for t in texts]

    with connect(migrated_db) as conn:
        embedder = _Counting({
            "Acme": REFERENCE, "release branch": REFERENCE, FACT: REFERENCE,
            f"Acme release branch. {FACT}": REFERENCE,
        })
        _write(conn, embedder)

    assert embedder.batches, "the episode embedded one text at a time"
    assert len(embedder.batches) == 2, (
        f"expected a names batch and a facts batch, got {embedder.batches}"
    )
    assert embedder.batches[0] == 2, "both entity names should share the first batch"
    assert embedder.singles == 0, (
        f"{embedder.singles} text(s) missed the prefetch and were embedded alone"
    )


def test_a_text_the_prefetch_did_not_predict_is_still_embedded(migrated_db):
    """The prediction is a list of call sites someone has to keep in step with
    the code, so it will eventually be wrong. When it is, the write must still
    be correct - only slower."""
    from echo_memory.ingestion.embeddings import Prefetched

    class _Inner(VectorEmbedder):
        def __init__(self, vectors):
            super().__init__(vectors)
            self.late: list[str] = []

        def embed(self, text):
            self.late.append(text)
            return super().embed(text)

    inner = _Inner({"Acme": REFERENCE, FACT: REFERENCE})
    prefetched = Prefetched(inner, ["Acme"])
    inner.late.clear()

    assert prefetched.embed("Acme") == REFERENCE, "a predicted text came from the batch"
    assert inner.late == [], "a predicted text was re-embedded"

    assert prefetched.embed(FACT) == REFERENCE, "an unpredicted text was still served"
    assert inner.late == [FACT]

    prefetched.embed(FACT)
    assert inner.late == [FACT], "an unpredicted text was not remembered"


def test_an_embedder_without_embed_many_still_works(migrated_db):
    """`Embedder` is a Protocol offered as swappable, so implementations exist
    outside this repository. Adding `embed_many` to it broke one the same day -
    echo-mem-cloud's StubEmbedder - with an AttributeError raised from inside a
    write that had already begun, rather than at import where it would have
    been obvious.

    Batching is an optimisation, and an optimisation is not allowed to be a
    breaking change to a published interface."""

    class _OldShape:
        """Exactly the protocol as it was before batching existed."""

        dimension = 384

        def __init__(self, vectors):
            self._vectors = vectors

        def embed(self, text):
            return VectorEmbedder(self._vectors).embed(text)

    with connect(migrated_db) as conn:
        embedder = _OldShape({
            "Acme": REFERENCE, "release branch": REFERENCE, FACT: REFERENCE,
            f"Acme release branch. {FACT}": REFERENCE,
        })
        assert not hasattr(embedder, "embed_many")

        result = _write(conn, embedder)

    assert result["edges_created"], "a write failed for an embedder without embed_many"
