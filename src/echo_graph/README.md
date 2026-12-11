# echo-graph

Exact adjacency over immutable, memory-mapped, per-scope CSR segments. For
bounded traversal inside one partition, where the alternative is one database
round trip per hop.

```python
from echo_graph import ScopeGraph

g = ScopeGraph.open(root, "tenant-42")   # None when the scope has no segment
if g is not None:
    with g:
        if g.fresh_as_of(now):
            one_hop = g.neighbours([node_id], as_of=now)
            edges = g.incident_edges([node_id], as_of=now)
        else:
            ...  # rebuild the scope, or fall back to your database
```

`open()` returns `None` rather than raising when a scope has no segment yet.
That is the ordinary state between a scope's first write and its first build,
not an error, and a caller that treats it as one will fail on every new
scope.

## Read this part first

**This does not take writes. At all.** It is a read structure projected from
tables you own, and that is the most likely misreading of "replaces Apache
AGE". Your database still does the writing, the transactions and the
durability; this only answers traversal faster.

If you need transactional graph writes, you still need AGE or an equivalent,
and every one of its issues still applies to that half of your system.

What a property-graph engine does that this cannot:

| | Cypher engine | echo-graph |
|---|---|---|
| CREATE / MERGE / SET / DELETE | yes | **no**, by design |
| arbitrary WHERE, CASE, list comprehensions | yes | fixed columns only: validity, kind, weight |
| property-map matching | yes | properties stay in your store |
| aggregation, ~60 scalar functions | yes | no |
| ad-hoc exploration from a console | yes | no query language |
| transactions | yes | no |
| multi-label modelling | yes | one `int8` kind code |

Bad fits, stated plainly: **unbounded or global traversal** (if your domain
has cross-scope edges this design is simply wrong for you); **very dense
graphs**, where one node with a million incident edges makes a slice enormous
and two hops quadratic; and anything needing rich predicates mid-traversal,
since you get ids back and materialise the rest yourself.

## Why a CSR rather than an index on an edge table

Variable-length traversal through a database runs one query per hop, and each
one re-reads the edge set, re-applies the validity predicate over the whole
scope, and re-sorts. A compressed sparse row over one scope answers a hop by
slicing one array: no plan, no join, no predicate the index cannot see, no
round trip.

The measurement that motivated it, on our own store: the same question
answered through Cypher planned as a sequential scan at **3.75 ms**, and as
an index-only scan against a plain table at **0.026 ms** — 144x, same data,
same question. This takes that one step further for reads shaped like
traversal rather than like lookup.

Independently, a 2025 study of in-memory dynamic graph storage
([arXiv:2502.10959](https://arxiv.org/abs/2502.10959), AMD EPYC 7543, eight
real graphs) finds CSR "consistently outperforms DGS methods, achieving
2.4-11.0x higher query performance and consuming 3.3-10.8x less memory" than
the transactional dynamic structures it was compared against. Those
structures exist to buy concurrent single-edge writes, and pay roughly an
order of magnitude for it. This design declines that trade explicitly.

## Layout

Dense local indices throughout. Nodes numbered `0..n_nodes-1` in ascending
external id order; edges `0..n_edges-1` in ascending external id order.

```
node_ids   int64[n_nodes]      external node id, ascending
indptr     int64[n_nodes+1]    CSR row offsets into the incidence arrays
indices    int32[2*n_edges]    the OTHER endpoint, as a local node index
inc_edge   int32[2*n_edges]    which edge this incidence slot came from
edge_ids   int64[n_edges]      external edge id, ascending
src, dst   int32[n_edges]      local node indices
t_valid    int64[n_edges]
t_invalid  int64[n_edges]      INT64_MAX for "still valid", never NULL
conf       float32[n_edges]
```

One hop is `indices[indptr[n] : indptr[n+1]]`.

Each edge is stored at **both** endpoints, because traversal that asks "edges
touching this node" needs incidence, not direction; a one-directional
structure answers half of each question. Ordering edges by external id is
load-bearing rather than tidy: it makes an ordered result free, which
reproducible evaluation depends on.

Validity is two `int64` columns inside the slice, not a property-map lookup.
A Cypher engine has no native temporal support, so the same model there is an
unindexed map read per edge.

## Freshness is all or nothing

A ranking can be reconciled against its source row by row — add what arrived,
subtract what was retracted, and the answer is still exact. **A traversal
cannot.** An edge written since the build *creates* a path rather than
reordering one, and no post-filter invents it.

So a reader checks `fresh_as_of(moment)` and returns **nothing** when it is
false, rather than a partial answer. The honest responses to a stale graph
are to rebuild it or to fall back to your database. Guessing is not among
them, and a structure that quietly answered from an incomplete graph would be
worse than one that is merely slow.

## Guarantees

Same as `echo_index`, and for the same reasons: atomic publish, durable fsync
including `F_FULLFSYNC` on macOS, refusal rather than guessing on a corrupt
or foreign file, owner-only permissions enforced by walking the root, and
zero-copy views asserted by test. A bug here costs a rebuild, never data.

One extra refusal worth naming: the builder refuses a scope whose edge
references an endpoint that is not present, rather than building a graph with
a dangling node. A traversal that walks into an invented node answers with
structure nobody wrote.

## Requirements

Python 3.11+, numpy. No database driver, no import outside this package and
`echo_segment`, enforced by a test.
