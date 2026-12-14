"""Echo Mem adapter.

Echo Mem runs in-process against a Postgres database rather than behind an
HTTP API, so this client does not inherit BaseApiClient: there is no base URL
to throttle and no transient HTTP error to retry. What it needs instead is a
connection and an embedder, both built once in __init__ from the environment.

Two things about this adapter are load bearing and are stated here because a
reader comparing backends will otherwise assume the usual arrangement.

**No model call at write.** Every other extraction-based backend in this repo
sends the turn to an LLM at ingest to decide what is worth keeping. Echo Mem
does not: the server never calls a model, and in production the calling agent
supplies the structure as part of a turn it was taking anyway. The harness has
no agent, so this adapter stores each turn verbatim as one fact. That is a
faithful run of the write path, and it means OMNIMEMEVAL_MODEL is unused here.

**This is the retrieval configuration, not the extraction one.** Because there
is no agent to extract, what gets benchmarked is Echo Mem as a store of turns
with retrieval over them, not Echo Mem as a store of agent-extracted facts.
Those are different systems with different recall and very different write
costs, and a number from this one should be reported as such.
"""

from __future__ import annotations

from .base_client import env_bool, env_int, env_str, require_env

__all__ = ["EchoMemClient"]

# Scratch scopes this harness owns.
#
# Nothing enforces this prefix. drop_scope deletes whatever scope it is handed,
# with no guard on the name, so the prefix is the ONLY thing standing between
# delete_all and a real store that happens to share a user_id. Keep every
# scope this adapter touches behind it, and never pass a caller's id straight
# through.
_SCOPE_PREFIX = "omnimemeval:"


class EchoMemClient:
    """In-process Echo Mem backend."""

    def __init__(self) -> None:
        from echo_memory.infra.pool import make_pool
        from echo_memory.ingestion.embeddings import LocalEmbedder

        database_url = require_env("ECHO_MEMORY_DATABASE_URL")
        self._pool = make_pool(database_url)
        self._conn = self._pool.connection().__enter__()
        # Local sentence embeddings, so a run costs no embedding API calls
        # either. The model is selectable by environment; the default is
        # all-MiniLM-L6-v2, whose effective rank the engine's own docstring
        # records as 43 of 384, so it is a known ceiling on these scores.
        self._embedder = LocalEmbedder()
        self._agent_id = env_str("ECHOMEM_AGENT_ID", "omnimemeval") or "omnimemeval"
        self._top_k_cap = env_int("ECHOMEM_TOP_K_CAP", 100)

        # Which of the two real configurations this run measures. They are
        # different systems and their numbers are not interchangeable; see the
        # module docstring and the README beside this file.
        self._extract = env_bool("ECHOMEM_EXTRACT", False)
        self._deferred = 0
        self._written = 0
        if self._extract:
            from echo_memory.cli import llm

            # Both-or-neither, enforced by the engine: a key with no model
            # names nothing to call, and a model with no key cannot call it.
            self._provider = llm.provider_from_env()
            self._complete = llm.complete

    # ── scope ────────────────────────────────────────────────────────────────

    @staticmethod
    def _group_id(user_id: str) -> str:
        """One scope per evaluated user.

        Echo Mem isolates by group_id, and isolation is the property the
        harness's own adapter tests check: a search for user A must never
        return a fact written for user B. Prefixing keeps these scopes
        distinguishable from a real store and inside what drop_scope allows.
        """
        return f"{_SCOPE_PREFIX}{user_id}"

    # ── write ────────────────────────────────────────────────────────────────

    def add(self, messages, user_id, batch_size=None) -> None:
        """Store this batch, in whichever configuration the run declared."""
        if self._extract:
            return self._add_extracted(messages, user_id)
        return self._add_verbatim(messages, user_id)

    def _add_extracted(self, messages, user_id) -> None:
        """Extract entities and facts first, then write them.

        This is the configuration Echo Mem actually sells. The agent normally
        does this work inside a turn it was taking anyway; a harness has no
        agent, so the adapter stands in for one using the model the harness
        designates, and that cost is reported rather than hidden.

        **The entities are not asserted new here, and that is the point.**
        Verbatim mode asserts them new so that turns stop superseding one
        another. Letting resolution run instead is what lets a later session
        land on an entity an earlier one created, and it is the only way a
        benchmark exercises the graph at all: ingested as turns, LoCoMo builds
        5,882 degree-1 leaves under one relation type, so no number from that
        shape says anything about the graph in either direction.

        Resolution refusing is therefore expected, and is counted rather than
        raised. `write_episode` DEFERS on ambiguity: it returns a dict with no
        edges and no error field. A run that did not count these would score a
        store far emptier than its ingest log implies, which is the failure
        that once cost a customer 25,000 facts.
        """
        from echo_memory.distil import candidates as extraction
        from echo_memory.ingestion.write_episode import write_episode

        turns = [
            f"[{m.get('chat_time')}] {m['content'].strip()}"
            if m.get("chat_time") else m["content"].strip()
            for m in messages
            if (m.get("content") or "").strip()
        ]
        if not turns:
            return

        group_id = self._group_id(user_id)
        result = extraction.extract(turns, self._provider, self._complete)
        for failure in result.failures:
            # A failed batch is not a failed run - thirty batches with one
            # timeout should yield twenty-nine batches of facts and a line
            # saying so - but it has to be visible, because silent loss here
            # reads as bad recall rather than as a missing ingest.
            print(f"echomem: extraction batch failed: {failure}", flush=True)

        for i, cand in enumerate(result.candidates):
            entities, facts = cand.as_episode()
            written = write_episode(
                self._conn, group_id, f"{user_id}-{i}",
                entities, facts, {}, self._embedder,
                project=f"{user_id}:{i}", agent_id=self._agent_id,
            )
            if written.get("edges_created"):
                self._written += 1
            else:
                self._deferred += 1

    def ingest_report(self) -> dict:
        """What the ingest actually stored, for the run to print.

        Deferrals are the number worth watching: they are writes that returned
        successfully and stored nothing.
        """
        return {
            "mode": "extracted" if self._extract else "verbatim",
            "facts_written": self._written,
            "writes_deferred": self._deferred,
            "model_calls_at_write": "one per 40-turn batch" if self._extract else 0,
        }

    def _add_verbatim(self, messages, user_id) -> None:
        """Write one fact per turn, verbatim, with no model call.

        Both entity mentions are asserted as new, and both assertions matter.
        A fact is an edge keyed by (source, target, relation_type), so without
        the per-utterance node every turn by one speaker supersedes the last
        and a conversation collapses to a single fact. And without asserting
        the speaker new, two speaker names whose embeddings sit close are
        flagged ambiguous, every fact touching the second is deferred, and the
        write returns successfully having stored nothing. An exact name match
        still overrides the assertion, so a speaker's later turns resolve onto
        the node their first one created.

        Both failures were found the expensive way on LoCoMo: the first turned
        419 turns into 18, the second silently dropped 344 of 680.
        """
        from echo_memory.ingestion.write_episode import write_episode

        group_id = self._group_id(user_id)

        for i, msg in enumerate(messages):
            content = (msg.get("content") or "").strip()
            if not content:
                continue
            speaker = msg.get("role") or "user"
            chat_time = msg.get("chat_time")
            # Same convention as the other backends: the timestamp rides in the
            # text, because write_episode dates a fact by when it was written
            # and these turns are replayed out of their own time.
            fact = f"[{chat_time}] {content}" if chat_time else content
            node = f"turn-{i}"

            result = write_episode(
                self._conn,
                group_id,
                msg.get("session_key") or "omnimemeval",
                [{"name": speaker, "type": "speaker"},
                 {"name": node, "type": "utterance"}],
                [{"source": speaker, "target": node,
                  "relation_type": "said", "fact": fact,
                  "confidence": "extracted"}],
                {node: {"resolved_to": "new"},
                 speaker: {"resolved_to": "new"}},
                self._embedder,
                project=f"{user_id}:{i}",
                agent_id=self._agent_id,
            )
            # A write that returns is not a write that stored. write_episode
            # defers on ambiguity and refuses over-long text, and in both cases
            # it returns a dict with no edges rather than raising. Letting that
            # pass would score a run against a store that is quietly empty.
            if result.get("edges_created"):
                self._written += 1
            else:
                raise RuntimeError(
                    f"echomem: write refused for {node} in {group_id}: "
                    f"{result.get('error') or result}"
                )

    # ── read ─────────────────────────────────────────────────────────────────

    def search(self, query, user_id, top_k) -> str:
        """Return newline-joined fact text, the shape generic_text_search wants."""
        from echo_memory.retrieval.query_memory import query_memory

        found = query_memory(
            self._conn,
            self._group_id(user_id),
            query,
            min(int(top_k), self._top_k_cap),
            self._embedder,
        )
        return "\n".join(
            f.get("fact", "") for f in found.get("facts", []) if f.get("fact")
        )

    # ── cleanup ──────────────────────────────────────────────────────────────

    def delete_all(self, user_id) -> None:
        from echo_memory.eval.sweep import drop_scope

        drop_scope(self._conn, self._group_id(user_id))
