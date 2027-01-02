"""Offline, no-model check on LongMemEval-S: do the has_answer turns reach the context?

Same policies as locomo_evidence.py. Run it with VERSION set to the ingest
--version and ECHO_MEMORY_DATABASE_URL pointing at that store. A long turn
is stored as parts, so an evidence turn counts as reached if any of its
parts is in the context.
Abstention questions (_abs) have no evidence and are skipped.
"""

from __future__ import annotations

import json
import os
import random
import re
import statistics as st
import sys

import psycopg

from echo_memory.ingestion.embeddings import LocalEmbedder
from echo_memory.retrieval.query_memory import query_memory

POLICIES = [
    ("top20", 20, 0, "plain"),
    ("top10", 10, 0, "plain"),
    ("top7+w1", 7, 1, "plain"),
    ("top4+w2", 4, 2, "plain"),
    ("top10+w1", 10, 1, "plain"),
    ("top20+w1", 20, 1, "plain"),
    ("top40", 40, 0, "deep"),
]
PART = re.compile(r"^\(part \d+/\d+\) ")


def _body(fact: str) -> str:
    fact = re.sub(r"^\[[^\]]*\]\s*", "", fact)
    return re.sub(r"\s+", " ", PART.sub("", fact)).strip()


def main(path: str) -> None:
    version = os.environ.get("VERSION", "full_verbatim")
    limit = int(os.environ.get("LIMIT", "0"))
    with open(path) as fh:
        data = json.load(fh)
    emb = LocalEmbedder()
    res = {p[0]: {"recall": [], "all": [], "chars": [], "facts": [], "type": []} for p in POLICIES}
    skipped = 0
    with psycopg.connect(os.environ["ECHO_MEMORY_DATABASE_URL"], autocommit=True) as conn:
        for ci, q in enumerate(data):
            if limit and ci >= limit:
                break
            if q["question_id"].endswith("_abs"):
                continue
            g = f"omnimemeval:lme_exper_user_{version}_{ci}"
            rows = conn.execute(
                "SELECT edge_id, fact FROM graph_edge WHERE group_id = %s"
                " AND t_invalid IS NULL ORDER BY edge_id",
                (g,),
            ).fetchall()
            if not rows:
                skipped += 1
                continue
            order = [r[0] for r in rows]
            pos = {e: i for i, e in enumerate(order)}
            text = dict(rows)
            bodies = [(e, _body(t)) for e, t in rows]
            # each evidence turn -> the set of edges (parts) that hold it
            ev_sets = []
            for sess in q["haystack_sessions"]:
                for turn in sess:
                    if not turn.get("has_answer"):
                        continue
                    content = re.sub(r"\s+", " ", turn["content"]).strip()
                    edges = {
                        e
                        for e, b in bodies
                        if b and (b == content or (len(b) > 40 and b in content))
                    }
                    if edges:
                        ev_sets.append(edges)
            if not ev_sets:
                skipped += 1
                continue
            runs = {
                "plain": query_memory(conn, g, q["question"], 20, emb),
                "deep": query_memory(conn, g, q["question"], 40, emb),
            }
            for name, k, w, which in POLICIES:
                ids = [int(f["fact_id"]) for f in runs[which].get("facts", [])][:k]
                seen: set[int] = set()
                picked: list[int] = []
                for e in ids:
                    if e not in pos:
                        continue
                    i = pos[e]
                    for x in order[max(0, i - w) : i + w + 1]:
                        if x not in seen:
                            seen.add(x)
                            picked.append(x)
                hit = sum(1 for s in ev_sets if s & seen)
                r = res[name]
                r["recall"].append(hit / len(ev_sets))
                r["all"].append(float(hit == len(ev_sets)))
                r["chars"].append(sum(len(text[x]) for x in picked))
                r["facts"].append(len(picked))
                r["type"].append(q["question_type"])

    n = len(res["top20"]["recall"])
    print(f"questions with mappable evidence: {n} (skipped {skipped})")
    print(f"{'policy':10} {'ev.recall':>9} {'all-ev':>7} {'facts':>6} {'chars':>8}")
    for name, *_ in POLICIES:
        r = res[name]
        print(
            f"{name:10} {st.mean(r['recall']):9.4f} {st.mean(r['all']):7.4f}"
            f" {st.mean(r['facts']):6.1f} {st.mean(r['chars']):8.0f}"
        )
    # paired bootstrap of each policy against top20, 2,000 resamples, seed 0
    rng = random.Random(0)
    base = res["top20"]["recall"]
    for name, *_ in POLICIES[1:]:
        diffs = [a - b for a, b in zip(res[name]["recall"], base, strict=True)]
        means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(2000))
        print(f"{name:10} vs top20 {st.mean(diffs):+.4f} [{means[49]:+.4f}, {means[1949]:+.4f}]")
    if os.environ.get("OUT"):
        with open(os.environ["OUT"], "w") as fh:
            json.dump(res, fh)


if __name__ == "__main__":
    main(sys.argv[1])
