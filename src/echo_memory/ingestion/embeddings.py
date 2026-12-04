"""Embedding: a local model, no external API call (see the design doc's MCP
tool contract "architecture pivot" note). Swappable behind the Embedder
protocol if local quality proves insufficient later."""

import os
import threading
from typing import Final, NamedTuple, Protocol


class Embedder(Protocol):
    dimension: int

    def embed(self, text: str) -> list[float]: ...

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        """Embed several texts at once, in order. **Optional.**

        Optional because this protocol is offered as swappable and gained this
        method after implementations already existed. Callers go through
        `_batch`, which falls back to a loop over `embed`, so an embedder
        written against the older shape still works - slower, same answers.


        A transformer forward pass has fixed overhead - tokenisation, tensor
        setup, the call into torch - that one text pays in full and twelve
        share. Measured on this machine: twelve texts one call each is 39.2 ms,
        the same twelve in one batch is 6.1 ms.

        `reindex` re-embeds every active fact in a scope: 290 of them cost
        2059.8 ms one at a time and 437.8 ms in batches, 4.7x, and that gap
        widens with the store.

        write_episode was measured as not benefiting, and that finding was
        wrong - not mismeasured, but taken against code where a single
        unindexed edge lookup was 93% of a write. Batching saved 83 ms of 4210
        and vanished into the noise. With that lookup fixed the same 21 texts
        an episode embeds cost 90.5 ms one at a time against 7.9 ms batched,
        out of a 330 ms write: a quarter of it.

        The lesson is about profiling, not embedders. A component's share of a
        total is only meaningful once the total is not dominated by a defect,
        and "we measured it and it did not help" is not durable while anything
        upstream is still broken.
        """
        ...


#: The width migration 0001 creates the embedding columns at, and so the width
#: of every store that has not been moved off it. It is NOT "the schema's
#: width" any more: `echo-memory embedding set` changes the columns, and
#: `active_model` reads back what a given store is actually at.
EMBEDDING_DIM = 384


class ModelSpec(NamedTuple):
    """What has to be known about a model before downloading it.

    `dim` decides whether a store can hold its vectors at all. `max_tokens` is
    the window the model reads and silently stops at, which is a separate
    failure and a quieter one: an over-long text embeds to its beginning and
    the rest can never be found by the vector channel. Both are checked
    against the loaded model, because this table is maintained by hand and the
    model is the thing that actually decides.
    """

    dim: int
    max_tokens: int


#: Models this project knows the shape of, so a typo is caught before a few
#: hundred megabytes are downloaded rather than after an insert fails.
#:
#: Not a ranking. Which is best on a given store is a measurement, and
#: `eval --ablate --embedder` is where it is made. The one thing this table
#: does assert is the pair of numbers each model has to match at load.
#:
#: The 384 group is what a store created by migration 0001 can hold without
#: moving. Everything below it needs `echo-memory embedding set`, which
#: rewrites both embedding columns and re-embeds the store.
KNOWN_MODELS: Final[dict[str, ModelSpec]] = {
    # 384, drop-in on an unmoved store
    "all-MiniLM-L6-v2": ModelSpec(384, 256),
    "all-MiniLM-L12-v2": ModelSpec(384, 256),
    "BAAI/bge-small-en-v1.5": ModelSpec(384, 512),
    "thenlper/gte-small": ModelSpec(384, 512),
    "intfloat/e5-small-v2": ModelSpec(384, 512),
    # 768
    "BAAI/bge-base-en-v1.5": ModelSpec(768, 512),
    "thenlper/gte-base": ModelSpec(768, 512),
    "intfloat/e5-base-v2": ModelSpec(768, 512),
    "nomic-ai/nomic-embed-text-v1.5": ModelSpec(768, 8192),
    "google/embeddinggemma-300m": ModelSpec(768, 2048),
    # 1024
    "BAAI/bge-large-en-v1.5": ModelSpec(1024, 512),
    "Qwen/Qwen3-Embedding-0.6B": ModelSpec(1024, 32768),
}

#: Kept so that code and tests written against the old name still import. It
#: says what it always said: which models fit an unmoved store.
KNOWN_384 = frozenset(n for n, s in KNOWN_MODELS.items() if s.dim == EMBEDDING_DIM)

MODEL_ENV = "ECHO_MEMORY_EMBEDDING_MODEL"


def configured_model() -> str:
    """The model name this process is set to use, without loading anything."""
    return os.environ.get(MODEL_ENV, "").strip() or LocalEmbedder.DEFAULT_MODEL


def spec_for(name: str) -> ModelSpec:
    """The known shape of `name`, or an error naming what is known.

    Refusing here rather than at the download is the whole point: an unknown
    name is usually a typo, and a typo should not cost several hundred
    megabytes and a few minutes before it is reported.
    """
    try:
        return KNOWN_MODELS[name]
    except KeyError:
        known = "\n  ".join(
            f"{n} ({s.dim}d, {s.max_tokens} tokens)"
            for n, s in sorted(KNOWN_MODELS.items(), key=lambda kv: (kv[1].dim, kv[0]))
        )
        raise ValueError(
            f"{MODEL_ENV}={name!r} is not a model this project knows the shape "
            f"of. Known:\n  {known}\n"
            f"A model of a width your store is not at needs "
            f"`echo-memory embedding set` first, which rewrites both embedding "
            f"columns and re-embeds every fact."
        ) from None


class LocalEmbedder:
    """The local sentence embedding model, selectable by environment.

    The default is `all-MiniLM-L6-v2`, and this docstring has described it as
    "a placeholder default pending real quality tuning, not a considered final
    choice" since the first commit. It is now measurably the ceiling: on this
    author's store its embeddings have an **effective rank of 43 of 384** by
    participation ratio, with half the variance in nineteen dimensions and a
    shared mean direction of norm 0.416. Anisotropy that severe is why
    unrelated facts score as similar, and it is what `recall@1` of 0.087 on
    BEAM's 1M split looks like from the outside.

    So the model is a parameter, which costs nothing and makes the comparison
    runnable. It was for a while a parameter bounded to one width, because the
    embedding columns were `vector(384)` from migration 0001 and a
    768-dimension model inserted nothing - it failed at the database rather
    than at the choice. That bound is gone: `echo-memory embedding set`
    rewrites the columns and re-embeds, and `KNOWN_MODELS` carries every width
    this project knows how to check.

    What has NOT changed is that the name is not free-form. An unknown name is
    refused with the list rather than after a few hundred megabytes of
    download, and the loaded model's real width and window are both checked
    against the table, because the table is maintained by hand.

    Lazy-loads, so importing this module never triggers a download; only
    calling embed() does.
    """

    DEFAULT_MODEL = "all-MiniLM-L6-v2"

    @property
    def MODEL_NAME(self) -> str:
        name = configured_model()
        spec_for(name)
        return name

    @property
    def dimension(self) -> int:
        """The width of this model's vectors, before loading it.

        A property rather than the class attribute it used to be, because the
        answer now depends on which model is configured. Callers that stored
        it once at construction still get a correct number; what they no
        longer get is 384 for a model that does not produce 384.
        """
        return spec_for(self.MODEL_NAME).dim

    @property
    def max_tokens(self) -> int:
        """Word pieces this model reads before it stops.

        Exposed because the alternative is what happened: a chunk size chosen
        for `all-MiniLM-L6-v2`'s 256 word pieces, written as a constant
        somewhere else, and silently wrong for every other model. A text past
        this window embeds to its beginning, and its tail cannot be reached by
        the vector channel at all - which is not an error anywhere, just a
        lower score.
        """
        return spec_for(self.MODEL_NAME).max_tokens

    def __init__(self):
        self._model = None
        # Loading takes about seven seconds and can now be asked for from two
        # places at once - a warm-up thread and a real query. Without the lock
        # both build a SentenceTransformer, which is the cost this exists to
        # pay once.
        self._lock = threading.Lock()

    def _load(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                import logging

                from sentence_transformers import SentenceTransformer

                # sentence-transformers logs device/model-load info at INFO by
                # default; an MCP stdio server's stderr is meant for structured
                # JSON logs (see infra/logging.py), not this library's own
                logging.getLogger("sentence_transformers").setLevel(logging.WARNING)
                name = self.MODEL_NAME
                spec = spec_for(name)
                model = SentenceTransformer(name)
                width = model.get_sentence_embedding_dimension()
                if width != spec.dim:
                    # Belt and braces: KNOWN_MODELS is a table somebody
                    # maintains and the model is the thing that actually
                    # decides. A mismatch caught here is a clear error; caught
                    # by the database it is an insert failing on every write.
                    raise ValueError(
                        f"{name} produces {width}-dimension vectors and "
                        f"KNOWN_MODELS says {spec.dim}. Correct the table "
                        f"before using it: the width decides what the store "
                        f"can hold."
                    )
                window = getattr(model, "max_seq_length", None)
                if window is not None and window != spec.max_tokens:
                    # Not fatal, because an embedder that reads a different
                    # window than recorded still returns correct vectors for
                    # whatever it did read. It is loud because the chunking
                    # derived from this number decides what is reachable, and
                    # a wrong number there is invisible in every test.
                    import logging

                    logging.getLogger(__name__).warning(
                        "%s reads %s word pieces, KNOWN_MODELS says %s; "
                        "chunking is sized from the table and will be wrong",
                        name, window, spec.max_tokens,
                    )
                self._model = model
        return self._model

    def warm(self) -> None:
        """Load the model now rather than inside someone's first question.

        Measured on this machine: constructing LocalEmbedder costs nothing and
        the first embed() costs 7.1 seconds, the second 6 milliseconds. Claude
        Desktop's own server log shows exactly that shape in production - two
        query_memory calls at 6099ms and 5994ms against others at 5ms.

        Lazy loading is right for the import, which is why it is there: a CLI
        that only prints a queue must not download a model. It is wrong for a
        long-lived server, which knows it will need the model and has an idle
        moment at startup to pay for it.
        """
        self.embed("warm")

    def embed(self, text: str) -> list[float]:
        model = self._load()
        return model.encode(text, normalize_embeddings=True, show_progress_bar=False).tolist()

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        """One forward pass for the lot. Order matches the input."""
        if not texts:
            return []
        model = self._load()
        return model.encode(
            texts, normalize_embeddings=True, show_progress_bar=False
        ).tolist()


def _batch(inner: Embedder, texts: list[str]) -> list[list[float]]:
    """`embed_many` when the embedder has one, a loop over `embed` when it does
    not.

    `Embedder` is a Protocol and its own docstring offers it as swappable, so
    implementations exist that this repository cannot see - a test double in a
    downstream service, someone's hosted model. Adding `embed_many` to the
    protocol made every one of them break at runtime rather than at import,
    with an AttributeError from inside a write that had already started. That
    happened the same day, to echo-mem-cloud's StubEmbedder.

    Batching is an optimisation. An optimisation is not allowed to be a
    breaking change to a published interface, so it degrades instead: an
    embedder with only `embed` gets the old cost and the same answers.
    """
    if hasattr(inner, "embed_many"):
        return inner.embed_many(texts)
    return [inner.embed(t) for t in texts]


class Prefetched:
    """An embedder that has already computed the texts it was told to expect.

    Wraps another embedder, embeds a predicted set in one batch, and serves
    those from memory. Anything unpredicted falls through to the wrapped
    embedder and is remembered, so a wrong prediction costs nothing but the
    saving - it can never change an answer, only how long it took.

    That fallback is the design, not a safety net bolted on. Threading a batch
    through every call site would mean write_episode, resolve_entities and
    _create_edge all agreeing in advance about exactly which strings get
    embedded, and the first branch anyone adds breaks the agreement silently.
    Here a missed text is served correctly and slowly, which is the failure
    mode to want.
    """

    def __init__(self, inner: Embedder, texts: list[str]):
        self._inner = inner
        self.dimension = inner.dimension
        wanted = list(dict.fromkeys(t for t in texts if t))
        self._cache = dict(zip(wanted, _batch(inner, wanted), strict=True))

    def embed(self, text: str) -> list[float]:
        hit = self._cache.get(text)
        if hit is None:
            hit = self._inner.embed(text)
            self._cache[text] = hit
        return hit

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.extend(texts)
        return [self._cache[t] for t in texts]

    def extend(self, texts: list[str]) -> None:
        """Add another batch, once its texts are known.

        An episode cannot predict everything at once. Resolution needs the
        entity names embedded before it can say which mentions are ambiguous,
        and which facts get written depends on that answer - a fact touching an
        ambiguous mention is deferred and never embedded at all. Prefetching
        every fact up front embedded work the write then threw away.
        """
        missing = [t for t in dict.fromkeys(texts) if t and t not in self._cache]
        if missing:
            self._cache.update(zip(missing, _batch(self._inner, missing), strict=True))
