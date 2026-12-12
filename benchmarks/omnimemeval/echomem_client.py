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

import os

from .base_client import env_int, env_str, require_env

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
            if not result.get("edges_created"):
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
