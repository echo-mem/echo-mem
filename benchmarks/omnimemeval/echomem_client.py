"""Echo Mem adapter.

Echo Mem runs in-process against a Postgres database rather than behind an
HTTP API, so this client does not inherit BaseApiClient: there is no base URL
to throttle and no transient HTTP error to retry. What it needs instead is a
connection and an embedder, both built once in __init__ from the environment.

**Two configurations, and they are two systems.** Echo Mem's server never
calls a model: in production the calling agent extracts entities and facts
as part of a turn it was taking anyway, and writes them. A harness has no
agent, so this adapter has to stand in for one, and there are two honest
ways to do that:

``verbatim`` (default)
    Each turn is stored as one fact, with no model call at all. This is
    Echo Mem as a store of turns with retrieval over them. It measures the
    retrieval stack, not the graph: every turn is its own leaf.

``extracted`` (``ECHOMEM_EXTRACT=1``)
    Each session is read once by the memory-service model (the harness's
    recommended ``gpt-4.1-mini-2025-04-14`` by default) with the prompt in
    ``EXTRACT_PROMPT``, which plays the agent: it returns entities and facts,
    and the adapter writes them through ``write_episode`` exactly as an
    agent's MCP call would. This is the configuration Echo Mem sells. Its
    model cost is metered per call and capped (``ECHOMEM_MAX_SPEND_USD``).

Report the two as two rows. A number from one is not evidence about the
other.

LoCoMo stores each conversation once, every session under the speaker A
user id with both speakers' turns, image captions and the session time, and
answers each question with one search (``shared_conv_search``), as the other
shared-store backends do. The default dual-speaker route would ingest every
session twice and double the extraction cost.

Configurable env vars:
    ECHO_MEMORY_DATABASE_URL   - a scratch database, never a live store (required)
    ECHOMEM_EXTRACT            - 1 for the extracted configuration
    ECHOMEM_EXTRACT_MODEL      - default gpt-4.1-mini-2025-04-14
    ECHOMEM_EXTRACT_API_KEY    - default ANSWER_API_KEY
    ECHOMEM_EXTRACT_BASE_URL   - default ANSWER_BASE_URL, else api.openai.com/v1
    ECHOMEM_MAX_SPEND_USD      - required in extracted mode; the run stops at it
    ECHOMEM_SPEND_LEDGER       - default results/echomem_spend.json
    ECHOMEM_TOP_K_CAP          - default 100
"""

from __future__ import annotations

import fcntl
import json
import re
import threading
from pathlib import Path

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


# ── extraction: the stand-in for the agent ───────────────────────────────────

DEFAULT_EXTRACT_MODEL = "gpt-4.1-mini-2025-04-14"
DEFAULT_BASE_URL = "https://api.openai.com/v1"

#: USD per million tokens, (input, output), for the models this adapter is
#: expected to be run with. A model not listed is refused rather than metered
#: at a guess: a cap computed from a wrong price is not a cap.
PRICES = {
    "gpt-4.1-mini-2025-04-14": (0.40, 1.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4o-mini-2024-07-18": (0.15, 0.60),
    "gpt-4o-mini": (0.15, 0.60),
}

#: Characters of conversation per extraction call. A LoCoMo session is far
#: below it; a LongMemEval or BEAM session with long assistant turns is split.
CHUNK_CHARS = 24_000

EXTRACT_PROMPT = """You maintain the long-term memory of an assistant. Read one
session of a conversation and write down every fact a person might later ask
about. Someone will be asked questions about this conversation weeks later
and will only see the facts you write, not the conversation.

Write a fact for:
- events and activities: what someone did, went to, made, bought, read,
  watched, started, finished, won, lost; with whom, where, and when
- plans and intentions, and whether they happened
- people and relationships: family, friends, partners, pets, colleagues,
  names, ages, jobs, where they live or moved
- preferences, likes and dislikes, opinions, beliefs, goals, feelings about
  something specific
- possessions, places, numbers, amounts, durations, counts
- changes: something that replaced, ended or updated an earlier state
- what the assistant told, recommended or listed for the user, when it is
  specific information the user may ask about again
- what a shared image shows, when the description is given

Rules:
- One atomic claim per fact. Split compound sentences.
- Each fact stands alone: use names, never pronouns ("Caroline", not "she").
  In a chat between a user and an assistant, call them "the user" and
  "the assistant" unless a name is given.
- Resolve relative time against the session date given in the header:
  "yesterday" in a session dated 8 May 2023 is "7 May 2023"; "last year" is
  "2022"; "next month" is "June 2023". Keep the original wording too when
  the resolution is uncertain ("the week before 9 June 2023").
- Keep specifics exactly: titles, names, numbers, brands, places.
- Do not invent or infer anything the conversation does not say.
- Skip greetings and small talk with no content.

Return STRICT JSON, one object with one key "facts", a list. Each item:
  {"subject": "<who or what the fact is about, a short name>",
   "subject_type": "<person|pet|place|organization|object|event|activity|topic|other>",
   "relation": "<short_snake_case verb phrase, e.g. adopted, moved_to, likes>",
   "object": "<the other thing, a short name, never a whole sentence>",
   "object_type": "<same choices as subject_type>",
   "fact": "<one standalone sentence stating the claim, with its date when known>"}
"""


class SpendCapReached(RuntimeError):
    """The run reached ECHOMEM_MAX_SPEND_USD. Nothing past it is called."""


class SpendLedger:
    """Model spend for this run, shared by every client and every worker.

    A JSON file under an exclusive lock, so two worker processes cannot both
    read 9.99, both call, and both write 10.01. Checked BEFORE each call
    against what has already been spent, so the overshoot is bounded by one
    call's cost, which at CHUNK_CHARS is well under a cent.
    """

    _lock = threading.Lock()

    def __init__(self, path: str, cap_usd: float) -> None:
        self.path = Path(path)
        self.cap = cap_usd
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _update(self, fn):
        with self._lock, open(self.path, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.seek(0)
            raw = fh.read()
            data = (
                json.loads(raw)
                if raw.strip()
                else {"usd": 0.0, "calls": 0, "input_tokens": 0, "output_tokens": 0}
            )
            data = fn(data)
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps(data, indent=2))
            return data

    def check(self) -> None:
        spent = self._update(lambda d: d)["usd"]
        if spent >= self.cap:
            raise SpendCapReached(
                f"echomem: spent ${spent:.4f} of the ${self.cap:.2f} cap "
                f"(ECHOMEM_MAX_SPEND_USD); stopping before the next model call"
            )

    def record(self, model: str, input_tokens: int, output_tokens: int) -> None:
        price_in, price_out = PRICES[model]
        usd = (input_tokens * price_in + output_tokens * price_out) / 1_000_000

        def add(d):
            d["usd"] = round(d["usd"] + usd, 6)
            d["calls"] += 1
            d["input_tokens"] += input_tokens
            d["output_tokens"] += output_tokens
            return d

        self._update(add)

    def read(self) -> dict:
        return self._update(lambda d: d)


AGENT_TOP_K = 20
AGENT_SNIPPET = 300
AGENT_PROMPT = (
    "You retrieve memories for someone who will answer a question from them. "
    "Call search with a query; read the results; search again with different "
    "words, names, dates or a narrower aspect if anything the question needs "
    "is missing. You may search at most {rounds} times. When the results "
    "cover the question, or more searching will not help, reply with the "
    "single word DONE. Do not answer the question yourself."
)
SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search",
        "description": "Search the user's memories. Returns up to 20 matching memories.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
}


def _openai_tool_chat(model, api_key, base_url):
    """One tool-calling turn: returns (assistant message dict, in, out tokens)."""
    clients = []

    def chat(messages, tools):
        if not clients:
            from openai import OpenAI

            clients.append(OpenAI(api_key=api_key, base_url=base_url))
        resp = clients[0].chat.completions.create(
            model=model, temperature=0, messages=messages, tools=tools
        )
        msg = resp.choices[0].message
        out = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            out["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.function.name, "arguments": c.function.arguments},
                }
                for c in msg.tool_calls
            ]
        return out, resp.usage.prompt_tokens, resp.usage.completion_tokens

    return chat


def _openai_complete(model, api_key, base_url):
    """A completion function returning (text, input_tokens, output_tokens).

    The client is built on first use, so `openai` is only needed by a run
    that calls a model, not by one that constructs the adapter.
    """
    clients = []

    def complete(system: str, prompt: str):
        if not clients:
            from openai import OpenAI

            clients.append(OpenAI(api_key=api_key, base_url=base_url))
        resp = clients[0].chat.completions.create(
            model=model,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        )
        usage = resp.usage
        return (resp.choices[0].message.content or "", usage.prompt_tokens, usage.completion_tokens)

    return complete


_SNAKE = re.compile(r"[^a-z0-9]+")


def _relation(raw: str) -> str:
    return _SNAKE.sub("_", (raw or "").strip().lower()).strip("_")[:60] or "related_to"


def _name(raw) -> str:
    return " ".join(str(raw or "").split())[:200]


def _render(messages) -> list[str]:
    """One line per turn: speaker, text, and an image caption when there is one."""
    lines = []
    for m in messages:
        text = (m.get("content") or "").strip()
        caption = m.get("image_caption") or m.get("blip_caption")
        if not text and not caption:
            continue
        speaker = m.get("name") or m.get("speaker") or m.get("role") or "user"
        # LoCoMo content already starts "Name: ..."; do not say the name twice.
        if text.startswith(f"{speaker}:"):
            line = text
        else:
            line = f"{speaker}: {text}"
        if caption:
            line += f" [shares an image: {caption}]"
        lines.append(line)
    return lines


MAX_FACT_CHARS = 4000  # write_episode.MAX_STRING_LEN; a longer fact is refused
MAX_VERBATIM_NODES = 50  # entities per write_episode call in echo-mem 0.8.0


def _split_text(text: str, limit: int) -> list[str]:
    """Cut text into pieces of at most limit characters, at whitespace."""
    parts = []
    while len(text) > limit:
        cut = text.rfind(" ", limit // 2, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def _chunks(lines: list[str], limit: int = CHUNK_CHARS) -> list[list[str]]:
    out, cur, size = [], [], 0
    for line in lines:
        if cur and size + len(line) > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(line[:limit])
        size += len(line)
    if cur:
        out.append(cur)
    return out


def episodes_from(
    facts: list[dict], date: str | None, max_entities: int = 50, max_facts: int = 200
):
    """Turn extracted facts into write_episode calls an agent could have made.

    Three rules write_episode enforces are honoured here rather than
    discovered as refusals:
    - an entity list per call is capped (50 before engine 0.8.1);
    - two facts in one call must not share (source, target, relation): from
      0.8.1 that is refused, before it one silently replaced the other, so
      same-identity facts are joined into one fact holding both sentences;
    - text has a length cap, so a joined fact is cut at 3,900 characters.

    The session date is written into each fact, because write_episode dates
    a fact by when it was written and these sessions are replayed out of
    their own time.
    """
    merged: dict[tuple, dict] = {}
    types: dict[str, str] = {}
    for f in facts:
        if not isinstance(f, dict):
            continue
        src, dst = _name(f.get("subject")), _name(f.get("object"))
        text = " ".join(str(f.get("fact") or "").split())
        if not src or not dst or not text:
            continue
        if src == dst:
            dst = f"{dst} ({_relation(f.get('relation'))})"
        types.setdefault(src, _name(f.get("subject_type")) or "other")
        types.setdefault(dst, _name(f.get("object_type")) or "other")
        if date:
            text = f"[{date}] {text}"
        key = (src, dst, _relation(f.get("relation")))
        if key in merged:
            joined = merged[key]["fact"] + " " + text
            merged[key]["fact"] = joined[:3900]
        else:
            merged[key] = {
                "source": src,
                "target": dst,
                "relation_type": key[2],
                "fact": text[:3900],
                "confidence": "extracted",
            }

    batches, ents, batch = [], set(), []
    for fact in merged.values():
        need = {fact["source"], fact["target"]} - ents
        if batch and (len(ents) + len(need) > max_entities or len(batch) >= max_facts):
            batches.append((ents, batch))
            ents, batch = set(), []
            need = {fact["source"], fact["target"]}
        ents |= need
        batch.append(fact)
    if batch:
        batches.append((ents, batch))
    return [([{"name": n, "type": types[n]} for n in sorted(e)], b) for e, b in batches]


def _neighbours(
    conn, group_id: str, ids: list[int], width: int
) -> dict[int, list[tuple[int, str]]]:
    """Each hit with the `width` live facts written either side of it, in write order.

    Edge ids come from one sequence, so within a scope they are write order,
    and a verbatim ingest writes turns in the order they were said. Other
    scopes written concurrently interleave ids but never appear here: every
    read is filtered to this group_id.
    """
    rows = conn.execute(
        """SELECT h.id, n.edge_id, n.fact
             FROM unnest(%s::bigint[]) AS h(id)
             CROSS JOIN LATERAL (
                 (SELECT edge_id, fact FROM public.graph_edge
                   WHERE group_id = %s AND t_invalid IS NULL AND t_expired IS NULL
                     AND edge_id < h.id ORDER BY edge_id DESC LIMIT %s)
                 UNION ALL
                 (SELECT edge_id, fact FROM public.graph_edge
                   WHERE group_id = %s AND t_invalid IS NULL AND t_expired IS NULL
                     AND edge_id >= h.id ORDER BY edge_id LIMIT %s)
             ) AS n""",
        (ids, group_id, width, group_id, width + 1),
    ).fetchall()
    out: dict[int, list[tuple[int, str]]] = {}
    for hit, edge_id, fact in rows:
        out.setdefault(int(hit), []).append((int(edge_id), fact))
    for window in out.values():
        window.sort(key=lambda kv: kv[0])
    return out


class EchoMemClient:
    """In-process Echo Mem backend."""

    def __init__(self) -> None:
        from echo_memory.infra.pool import make_pool
        from echo_memory.ingestion.embeddings import LocalEmbedder

        database_url = require_env("ECHO_MEMORY_DATABASE_URL")
        self._pool = make_pool(database_url)
        self._conn_cm = None
        self._connect()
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
        # Agentic retrieval: a model chooses the queries and may search again
        # after reading results. Not the OmniMemEval protocol (one search,
        # then answer), so its numbers are a separate, labelled row.
        self._agentic_rounds = env_int("ECHOMEM_AGENTIC_ROUNDS", 0)
        # Read a store ingested under another run's version name, so a
        # retrieval-only arm reuses that ingest instead of paying for it again.
        # Context assembly, both off by default so the protocol row is
        # unchanged. ECHOMEM_WIDEN=N adds the N turns written before and after
        # each hit; in a verbatim store write order is transcript order, so a
        # matched question arrives with the answer that followed it.
        # ECHOMEM_ORDER=transcript hands the context over in the order it was
        # said rather than the order it scored. Measured offline on the full
        # LoCoMo store (1,532 questions, no model): top-7 widened by one turn
        # carried the gold evidence for 0.724 of it against 0.676 for top-20,
        # in fewer characters (3,444 against 3,709).
        self._widen = max(0, env_int("ECHOMEM_WIDEN", 0))
        order = (env_str("ECHOMEM_ORDER", "score") or "score").lower()
        if order not in ("score", "transcript"):
            raise ValueError(f"ECHOMEM_ORDER must be score or transcript, not {order!r}")
        self._order = order
        rewrite = env_str("ECHOMEM_SCOPE_REWRITE", "") or ""
        self._rewrite = tuple(rewrite.split("=", 1)) if "=" in rewrite else None
        self._searches = 0
        self._search_calls = 0
        self._deferred = 0
        self._written = 0
        self._facts_stored = 0
        self._turn_seq = 0
        self._reconnects = 0
        self._split_turns = 0
        self._resolved_new = 0
        self._refused = 0
        self._extract_failures = 0
        if self._agentic_rounds:
            self._agent_model = env_str("ECHOMEM_AGENTIC_MODEL", DEFAULT_EXTRACT_MODEL)
            if self._agent_model not in PRICES:
                raise ValueError(f"echomem: no price for {self._agent_model!r}")
            key = env_str("ANSWER_API_KEY")
            cap = env_str("ECHOMEM_MAX_SPEND_USD")
            if not key or not cap:
                raise ValueError(
                    "echomem: agentic retrieval needs ANSWER_API_KEY and ECHOMEM_MAX_SPEND_USD"
                )
            self._agent_ledger = SpendLedger(
                env_str("ECHOMEM_SPEND_LEDGER", "results/echomem_spend.json"), float(cap)
            )
            self._agent_chat = _openai_tool_chat(
                self._agent_model, key, env_str("ANSWER_BASE_URL") or DEFAULT_BASE_URL
            )
        if self._extract:
            self._model = env_str("ECHOMEM_EXTRACT_MODEL", DEFAULT_EXTRACT_MODEL)
            if self._model not in PRICES:
                raise ValueError(
                    f"echomem: no price for {self._model!r}, so its spend cannot be "
                    f"capped; known models: {sorted(PRICES)}"
                )
            api_key = env_str("ECHOMEM_EXTRACT_API_KEY") or env_str("ANSWER_API_KEY")
            if not api_key:
                raise ValueError(
                    "echomem: extracted mode needs ECHOMEM_EXTRACT_API_KEY or "
                    "ANSWER_API_KEY; refusing to fall back to verbatim"
                )
            cap = env_str("ECHOMEM_MAX_SPEND_USD")
            if not cap:
                raise ValueError(
                    "echomem: extracted mode needs ECHOMEM_MAX_SPEND_USD, the "
                    "dollar cap the run stops at"
                )
            base_url = (
                env_str("ECHOMEM_EXTRACT_BASE_URL")
                or env_str("ANSWER_BASE_URL")
                or DEFAULT_BASE_URL
            )
            self._ledger = SpendLedger(
                env_str("ECHOMEM_SPEND_LEDGER", "results/echomem_spend.json"), float(cap)
            )
            self._complete = _openai_complete(self._model, api_key, base_url)

    # ── connection ───────────────────────────────────────────────────────────

    def _connect(self) -> None:
        if self._conn_cm is not None:
            import psycopg

            # Returning a dead connection to the pool can itself fail on the
            # closed socket; the pool discards it either way.
            try:
                self._conn_cm.__exit__(None, None, None)
            except psycopg.Error as exc:
                print(f"echomem: discarding closed connection: {exc}", flush=True)
        self._conn_cm = self._pool.connection()
        self._conn = self._conn_cm.__enter__()

    def _db(self, fn, *args, **kwargs):
        """Call fn(conn, ...), reconnecting once if the connection was closed.

        A pilot lost most of a LongMemEval run when the laptop slept and the
        server dropped the connection: every later write failed on a dead
        socket. A retried write is safe here: the same facts again are a
        restatement, not a second copy.
        """
        import psycopg

        try:
            return fn(self._conn, *args, **kwargs)
        except psycopg.OperationalError:
            if not self._conn.closed:
                raise
            self._reconnects += 1
            print("echomem: connection closed, reconnecting once", flush=True)
            self._connect()
            return fn(self._conn, *args, **kwargs)

    # ── scope ────────────────────────────────────────────────────────────────

    def _read_scope(self, user_id: str) -> str:
        if self._rewrite:
            user_id = user_id.replace(*self._rewrite)
        return self._group_id(user_id)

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

    def add(
        self, messages, user_id, batch_size=None, *, session_key=None, chat_time=None, speakers=None
    ) -> None:
        """Store one session, in whichever configuration the run declared."""
        if chat_time:
            for m in messages:
                m.setdefault("chat_time", chat_time)
        if self._extract:
            return self._add_extracted(messages, user_id, session_key)
        return self._add_verbatim(messages, user_id)

    def _write(self, group_id, session_id, entities, facts, project) -> None:
        """One write_episode call, as an agent would make it, checked.

        Resolution runs: entities are NOT asserted new, so a name a later
        session repeats lands on the node an earlier one made. That is what
        gives the graph edges to walk.

        A deferral is answered the way an agent with no better knowledge
        would answer it: each ambiguous mention is a new entity. Merging
        onto a guess is the one thing worse than a duplicate node. The
        retry is the same call, so facts already stored are restatements.
        """
        from echo_memory.ingestion.write_episode import write_episode

        result = self._db(
            write_episode,
            group_id,
            session_id,
            entities,
            facts,
            {},
            self._embedder,
            project=project,
            agent_id=self._agent_id,
        )
        ambiguous = [a["mention"] for a in result.get("ambiguous_entities") or []]
        stored = list(result.get("edges_created") or [])
        if ambiguous:
            self._resolved_new += len(ambiguous)
            again = self._db(
                write_episode,
                group_id,
                session_id,
                entities,
                facts,
                {m: {"resolved_to": "new"} for m in ambiguous},
                self._embedder,
                project=project,
                agent_id=self._agent_id,
            )
            stored += list(again.get("edges_created") or [])
            result = again
        if result.get("error"):
            self._refused += 1
            print(f"echomem: write refused in {group_id}: {result['error']}", flush=True)
            return
        if stored:
            self._written += 1
            self._facts_stored += len(stored)
        elif result.get("ambiguous_entities"):
            self._deferred += 1

    def _add_extracted(self, messages, user_id, session_key=None) -> None:
        """Read the session with the memory-service model, then write.

        This is the configuration Echo Mem actually sells. The agent normally
        does this work inside a turn it was taking anyway; a harness has no
        agent, so the adapter stands in for one with EXTRACT_PROMPT, and the
        model cost is metered and capped rather than hidden.
        """
        lines = _render(messages)
        if not lines:
            return
        date = next((m.get("chat_time") for m in messages if m.get("chat_time")), None)
        group_id = self._group_id(user_id)
        session_id = session_key or f"{user_id}-session"

        for n, chunk in enumerate(_chunks(lines)):
            self._ledger.check()
            header = f"Session date: {date}\n\n" if date else "Session date: unknown\n\n"
            try:
                text, tokens_in, tokens_out = self._complete(
                    EXTRACT_PROMPT, header + "\n".join(chunk)
                )
            except SpendCapReached:
                raise
            except Exception as e:  # noqa: BLE001 - counted and shown, never silent
                self._extract_failures += 1
                print(f"echomem: extraction call failed: {e}", flush=True)
                continue
            self._ledger.record(self._model, tokens_in, tokens_out)
            try:
                facts = json.loads(text).get("facts") or []
            except (ValueError, AttributeError):
                self._extract_failures += 1
                print(f"echomem: extraction returned non-JSON: {text[:200]!r}", flush=True)
                continue
            for k, (entities, batch) in enumerate(episodes_from(facts, date)):
                self._write(
                    group_id,
                    f"{session_id}-{n}-{k}",
                    entities,
                    batch,
                    project=f"{user_id}:{session_id}",
                )

    def ingest_report(self) -> dict:
        """What the ingest actually stored, for the run to print.

        Deferrals and refusals are the numbers worth watching: they are
        writes that returned successfully and stored nothing.
        """
        report = {
            "mode": "extracted" if self._extract else "verbatim",
            "episodes_written": self._written,
            "facts_written": self._facts_stored,
            "turns_split": self._split_turns,
            "reconnects": self._reconnects,
            "questions_searched": self._searches,
            "search_calls": self._search_calls,
            "writes_deferred": self._deferred,
            "writes_refused": self._refused,
            "ambiguous_resolved_new": self._resolved_new,
            "extraction_failures": self._extract_failures,
            "widen": self._widen,
            "order": self._order,
        }
        if self._extract:
            report["model"] = self._model
            report["spend"] = self._ledger.read()
        return report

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
            caption = msg.get("image_caption") or msg.get("blip_caption")
            if caption:
                content = f"{content} [shares an image: {caption}]".strip()
            if not content:
                continue
            speaker = msg.get("name") or msg.get("role") or "user"
            chat_time = msg.get("chat_time")
            # Same convention as the other backends: the timestamp rides in the
            # text, because write_episode dates a fact by when it was written
            # and these turns are replayed out of their own time.
            prefix = f"[{chat_time}] " if chat_time else ""
            # Numbered across the client's life, not per call. Per call, turn
            # 0 of the second session had the same name as turn 0 of the
            # first, resolved onto it by exact match, and replaced it.
            self._turn_seq += 1
            node = f"turn-{self._turn_seq}"
            # A fact holds at most MAX_STRING_LEN characters, and long
            # assistant turns in LongMemEval and BEAM run to tens of
            # thousands; the pilot refused those sessions outright. A long
            # turn is stored as consecutive parts, each its own utterance
            # node, so every part is retrievable and none supersedes another.
            parts = _split_text(content, MAX_FACT_CHARS - len(prefix) - 16)
            if len(parts) > 1:
                self._split_turns += 1
            nodes = [node] if len(parts) == 1 else [f"{node}.{k + 1}" for k in range(len(parts))]
            facts = [
                {
                    "source": speaker,
                    "target": n,
                    "relation_type": "said",
                    "fact": prefix
                    + (part if len(parts) == 1 else f"(part {k + 1}/{len(parts)}) {part}"),
                    "confidence": "extracted",
                }
                for k, (n, part) in enumerate(zip(nodes, parts))
            ]
            # One call carries at most MAX_VERBATIM_NODES entities, the speaker
            # included. A BEAM turn of 452,000 characters is 82 parts, so the
            # parts go out in as many calls as they need; each part is its own
            # node, so nothing in a later call supersedes an earlier one.
            per_call = MAX_VERBATIM_NODES - 1
            for at in range(0, len(nodes), per_call):
                batch_nodes = nodes[at : at + per_call]
                batch_facts = facts[at : at + per_call]
                result = self._db(
                    write_episode,
                    group_id,
                    msg.get("session_key") or "omnimemeval",
                    [{"name": speaker, "type": "speaker"}]
                    + [{"name": n, "type": "utterance"} for n in batch_nodes],
                    batch_facts,
                    {
                        speaker: {"resolved_to": "new"},
                        **{n: {"resolved_to": "new"} for n in batch_nodes},
                    },
                    self._embedder,
                    project=f"{user_id}:{i}",
                    agent_id=self._agent_id,
                )
                # A write that returns is not a write that stored. write_episode
                # defers on ambiguity and refuses over-long text, and in both
                # cases it returns a dict with no edges rather than raising.
                # Letting that pass would score a run against a store that is
                # quietly empty.
                if len(result.get("edges_created") or []) != len(batch_facts):
                    raise RuntimeError(
                        f"echomem: write refused for {node} in {group_id}: "
                        f"{result.get('error') or result}"
                    )
                self._facts_stored += len(batch_facts)
            self._written += 1

    # ── read ─────────────────────────────────────────────────────────────────

    def search(self, query, user_id, top_k) -> str:
        """Return newline-joined fact text, the shape generic_text_search wants."""
        if self._agentic_rounds:
            return self._agentic_search(query, user_id)
        return "\n".join(self._facts(query, self._read_scope(user_id), top_k))

    def _facts(self, query, group_id, top_k) -> list[str]:
        from echo_memory.retrieval.query_memory import query_memory

        self._search_calls += 1
        found = self._db(
            query_memory,
            group_id,
            query,
            min(int(top_k), self._top_k_cap),
            self._embedder,
        )
        hits = [(int(f["fact_id"]), f["fact"]) for f in found.get("facts", []) if f.get("fact")]
        if not self._widen and self._order == "score":
            return [text for _, text in hits]
        picked: dict[int, str] = {}
        if self._widen and hits:
            around = self._db(_neighbours, group_id, [e for e, _ in hits], self._widen)
            for e, text in hits:
                # Each hit's window in the order it was said, windows in the
                # order the hits scored, every fact once.
                for n, t in around.get(e, [(e, text)]):
                    picked.setdefault(n, t)
        else:
            picked = dict(hits)
        items = list(picked.items())
        if self._order == "transcript":
            items.sort(key=lambda kv: kv[0])
        return [text for _, text in items]

    def _agentic_search(self, question, user_id) -> str:
        """Let the model search up to N times, then hand back everything found.

        The model sees each result clipped to AGENT_SNIPPET characters, enough
        to judge relevance and choose the next query; the answer step gets the
        full text of every distinct fact retrieved, in first-seen order. The
        answer prompt and the judge are the harness's own and are untouched:
        only who writes the queries changes.
        """
        group_id = self._read_scope(user_id)
        seen: dict[str, None] = {}
        messages = [
            {"role": "system", "content": AGENT_PROMPT.format(rounds=self._agentic_rounds)},
            {"role": "user", "content": question},
        ]
        self._searches += 1
        for _ in range(self._agentic_rounds):
            self._agent_ledger.check()
            msg, tin, tout = self._agent_chat(messages, [SEARCH_TOOL])
            self._agent_ledger.record(self._agent_model, tin, tout)
            calls = msg.get("tool_calls") or []
            if not calls:
                break
            messages.append(msg)
            for call in calls:
                try:
                    q = json.loads(call["function"]["arguments"]).get("query") or question
                except (ValueError, AttributeError):
                    q = question
                facts = self._facts(q, group_id, AGENT_TOP_K)
                for f in facts:
                    seen.setdefault(f, None)
                listing = "\n".join(f"- {f[:AGENT_SNIPPET]}" for f in facts) or "(nothing found)"
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": listing})
        if not seen:  # the model never searched: fall back to the question itself
            for f in self._facts(question, group_id, AGENT_TOP_K):
                seen.setdefault(f, None)
        return "\n".join(seen)

    # ── cleanup ──────────────────────────────────────────────────────────────

    def delete_all(self, user_id) -> None:
        from echo_memory.eval.sweep import drop_scope

        self._db(drop_scope, self._group_id(user_id))
