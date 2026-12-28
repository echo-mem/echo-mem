"""Offline, no-model check: does the gold evidence turn reach the answer context?

For every LoCoMo question the harness scores (categories 1-4), run the same
query_memory call the OmniMemEval adapter makes against a verbatim store, and
report what fraction of the question's evidence turns the context carries,
under several ways of assembling that context:

  topK      the adapter today: top-K by score
  topK+wN   each hit widened to the N turns written either side of it
            (ECHOMEM_WIDEN); in a verbatim store write order is transcript order
  sessK     the engine's own expand_sessions candidates, for comparison

Ordering does not change recall, so it is not measured here; that needs the
answer model. Costs nothing to run: local embeddings, no API calls.

  ECHO_MEMORY_DATABASE_URL=postgresql://.../omni_full_verbatim_locomo \\
  VERSION=full_verbatim python locomo_evidence.py OmniMemEval/data/locomo/locomo10.json
"""

from __future__ import annotations

import json
import os
import re
import statistics as st
import sys

import psycopg

from echo_memory.ingestion.embeddings import LocalEmbedder
from echo_memory.retrieval.query_memory import query_memory

# name, how many hits, widening, which retrieval
POLICIES = [
    ("top20", 20, 0, "plain"),
    ("top10", 10, 0, "plain"),
    ("top7+w1", 7, 1, "plain"),
    ("top4+w2", 4, 2, "plain"),
    ("top10+w1", 10, 1, "plain"),
    ("top20+w1", 20, 1, "plain"),
    ("top40", 40, 0, "deep"),
    ("sess20", 20, 0, "sessions"),
]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _evidence_map(conv: dict, text: dict[int, str]) -> dict[str, int]:
    """dia_id -> edge_id, by matching "Speaker: text" against the stored fact."""
    by_body: dict[str, int] = {}
    for e, t in text.items():
        body = _norm(re.sub(r"^\[[^\]]*\]\s*", "", t)).split(" [shares an image:")[0]
        by_body.setdefault(body, e)
    out = {}
    for key, turns in conv.items():
        if not re.fullmatch(r"session_\d+", key):
            continue
        for turn in turns:
            e = by_body.get(_norm(f"{turn['speaker']}: {turn['text']}"))
            if e is not None:
                out[turn["dia_id"]] = e
    return out


def main(path: str) -> None:
    version = os.environ.get("VERSION", "full_verbatim")
    with open(path) as fh:
        samples = json.load(fh)
    emb = LocalEmbedder()
    res = {p[0]: {"recall": [], "all": [], "chars": [], "facts": []} for p in POLICIES}
    with psycopg.connect(os.environ["ECHO_MEMORY_DATABASE_URL"], autocommit=True) as conn:
        for ci, sample in enumerate(samples):
            g = f"omnimemeval:locomo_exp_user_{ci}_speaker_a_{version}"
            rows = conn.execute(
                "SELECT edge_id, fact FROM graph_edge WHERE group_id = %s"
                " AND t_invalid IS NULL ORDER BY edge_id",
                (g,),
            ).fetchall()
            order = [r[0] for r in rows]
            pos = {e: i for i, e in enumerate(order)}
            text = dict(rows)
            dia = _evidence_map(sample["conversation"], text)
            for qa in sample["qa"]:
                if qa.get("category") == 5:
                    continue
                ev = {
                    dia[p.strip()]
                    for d in qa.get("evidence", [])
                    for p in re.split(r"[;,]\s*", d)
                    if p.strip() in dia
                }
                if not ev:
                    continue
                q = qa["question"]
                runs = {
                    "plain": query_memory(conn, g, q, 20, emb),
                    "deep": query_memory(conn, g, q, 40, emb),
                    "sessions": query_memory(conn, g, q, 20, emb, expand_sessions=True),
                }
                for name, k, w, which in POLICIES:
                    ids = [int(f["fact_id"]) for f in runs[which].get("facts", [])][:k]
                    picked: list[int] = []
                    seen: set[int] = set()
                    for e in ids:
                        if e not in pos:
                            continue
                        i = pos[e]
                        for x in order[max(0, i - w) : i + w + 1]:
                            if x not in seen:
                                seen.add(x)
                                picked.append(x)
                    hit = len(ev & seen)
                    r = res[name]
                    r["recall"].append(hit / len(ev))
                    r["all"].append(float(hit == len(ev)))
                    r["chars"].append(sum(len(text[x]) for x in picked))
                    r["facts"].append(len(picked))

    n = len(res["top20"]["recall"])
    print(f"questions with mappable evidence: {n}")
    print(f"{'policy':10} {'ev.recall':>9} {'all-ev':>7} {'facts':>6} {'chars':>7}")
    for name, *_ in POLICIES:
        r = res[name]
        print(
            f"{name:10} {st.mean(r['recall']):9.4f} {st.mean(r['all']):7.4f}"
            f" {st.mean(r['facts']):6.1f} {st.mean(r['chars']):7.0f}"
        )
    if os.environ.get("OUT"):
        with open(os.environ["OUT"], "w") as fh:
            json.dump(res, fh)


if __name__ == "__main__":
    main(sys.argv[1])
