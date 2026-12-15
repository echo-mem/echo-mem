# The MCP surface

The engine registers nine MCP tools over stdio. The hosted endpoint serves a
subset of them, named below rather than counted: this document lives in the
engine, and the engine cannot read the cloud repository to check a figure about
it. A number nothing can verify is the kind this project keeps having to
withdraw.

Every schema below was read from the live registry
(`asyncio.run(echo_memory.server.server.list_tools())`) rather than from the
source, because the source is where a parameter gets added and the registry is
what an agent actually sees. `tests/unit/test_readme_claims.py` pins the count
for the same reason.

---

## Connecting a client

```bash
echo-memory adopt                   # every MCP client on the machine, each with its own agent id
echo-memory install --for claude    # one client, project scoped: claude, cursor, codex, or all
echo-memory connect <key>           # the hosted service instead of a local Postgres
```

### Claude Desktop needs a different shape, and used to be told the wrong one

Claude Code and Cursor accept an HTTP entry:

```json
{ "type": "http", "url": "https://api.echo-mem.com/mcp",
  "headers": { "Authorization": "Bearer <key>" } }
```

**Claude Desktop does not.** It reads that entry, rejects it, writes

```
Skipped invalid MCP server config entries: [echo-memory]
```

to `~/Library/Logs/Claude/main.log`, and starts with no memory at all. Until
0.6.3 `echo-memory connect` wrote the HTTP entry to every client and printed
`replaced Claude Desktop`, so the failure was invisible: the command reported
success and the symptom arrived days later as "it does not remember anything",
with nothing connecting the two.

Desktop now gets a stdio bridge instead, written for you:

```json
{ "command": "/abs/path/to/node",
  "args": ["/abs/path/to/npx-cli.js", "-y", "mcp-remote@0.16.7",
           "https://api.echo-mem.com/mcp",
           "--header", "Authorization:${AUTH}"],
  "env": { "AUTH": "Bearer <key>" } }
```

Three details are deliberate. The paths are absolute because Desktop launches
servers without a login shell, so a node installed by fnm, nvm or Homebrew is
not on the PATH it inherits. The token is in `env` rather than `args` because
an argument vector is visible to every process through `ps`. And `mcp-remote`
is pinned rather than `@latest`, which resolves at every client launch and
would break every install at once on one bad upstream release.

Desktop therefore needs Node 18+. Claude Code does not.

---

## The tools

`scope` is `"solo"` or `"shared"` on a self-hosted install and raises on
anything else. Hosted keys resolve it against the account and its memories.

### `write_episode`

| | |
|---|---|
| required | `scope`, `session_id`, `entities`, `facts` |
| optional | `entity_resolutions`, `assume_new` (default `false`) |

A fact is `{source, target, relation_type, fact, confidence}` where `source`
and `target` must both name an entity in the same call, and `confidence` is one
of **`extracted`**, **`inferred`**, **`ambiguous`**. An optional `causal_hint`
takes one of `caused_by`, `led_to`, `enabled_by`, `blocked_by`, `contradicts`,
or is omitted; a value outside that set is refused rather than dropped, because
a hint nothing can traverse makes a fact read as causally typed while answering
nothing.

**A write that returns is not a write that stored.** Three outcomes come back
with no exception:

- `stored: false, not_stored: "deferred"` — an entity mention matched several
  existing nodes and the call wrote nothing. Resolve it by passing
  `entity_resolutions: {"<mention>": {"resolved_to": "new"}}` or the id of the
  node you meant.
- `stored: false, not_stored: "refused"` — a validation failure, with the
  reason in `error`.
- `restated` — the claim already existed; the existing edge was kept.

Check `stored` on every call. This is the single most common way a caller
believes it has written something it has not.

**What a write retires.** A fact's identity is `(scope, source, target,
relation_type)`. Writing the same four again with different text supersedes:
the old fact is closed, not deleted, and comes back in `superseded` as
`{fact_id, replaced, with}`. A different `target` is a different fact, so
`Alice employed_by Acme` followed by `Alice employed_by Globex` leaves **both
live** unless `employed_by` has been declared single-valued in that scope with
[`declare_relation`](#declare_relation). Once it has:

- The new value retires every live value the subject held for that relation.
  Each one is in `superseded` with `cardinality: "single"`, and each writes a
  `fact_superseded` audit entry carrying the retired text.
- **Valid time decides, not arrival order.** A fact may carry `valid_from`
  (unix seconds; absent means now). One whose `valid_from` is earlier than the
  current value's does not replace it. It is stored already closed at the
  moment the subject's next value began, returned by an `as_of` read inside
  that window and by no current read, and reported in `backdated` as
  `{fact_id, fact, valid_until, current_fact_id, current}`. `stored` is true:
  the fact was written. It is not the current value, and `backdated` is how
  the response says so.
- **Windows do not overlap.** Each value is true from its own `valid_from`
  until the next one's, whatever order they were written in. A fact landing in
  the middle of recorded history ends the already retired fact before it at
  that instant, with an `invalidated` audit entry, since that fact is in no
  `superseded` list.
- **A tie costs one second.** Two values with the same instant fall back to
  arrival order, and the earlier is closed one second after it opened rather
  than at the instant it opened: an empty window is invisible to every `as_of`
  read, so the value would not have been retired, it would have vanished. For
  that one second both are true. Two values of one single-valued relation in
  one episode tie this way; the last in the list is current.
- Rewriting the same value (same target, new text) supersedes exactly as it
  does on an undeclared relation.
- An exact restatement is still `restated`, including a re-sent backdated
  fact.

The rule is last writer wins within valid time, and it trusts entity
resolution: a mention resolved onto the wrong node retires that node's value,
where on an undeclared relation it would only have added a stray fact.

**Which relation names a subject already has.** The name is the key, so a
corrected value written under a new name (`employed_by`, then `works_at`)
retires nothing, declared or not. When a write puts a relation name on a
subject that has never carried it, and the subject already holds other live
facts, the response includes:

```json
"relation_hints": {
  "note": "...",
  "subjects": [{"subject": "Alice", "relation_type": "works_at",
                "existing": [{"relation_type": "employed_by", "facts": 1}],
                "existing_count": 1}]
}
```

`existing` is the subject's live relation names, most recently written first,
at most five, with `existing_count` counting all of them; at most five
subjects are reported per call. Only the subject end is read, because that is
the end `single` keys on. A name the subject once carried and no longer does
still counts as its own, so writing it again is silent, and so does any name
declared the same slot with [`alias_relation`](#alias_relation), which is
what to call when the new name is a later value of an existing one. It is
advice: it is
computed after the write commits, nothing stored depends on it, and the key is
absent when there is nothing to say. Measured before this existed, agents
reused a relation name for the same slot 0.190 of the time (#298).

### `query_memory`

| | |
|---|---|
| required | `scope` |
| optional | `query`, `top_k` (10), `digest` (false), `as_of`, `known_at`, `about`, `include_superseded` (false) |

Vector and lexical channels fused by reciprocal rank. `digest: true` ignores
`query` and returns the most recently valid facts instead of ranking — an
opt-in "catch me up", never automatic.

`as_of` is a unix second and reads the store as it stood then:
`t_valid <= as_of` and the fact not yet superseded. This is the capability most
competitors do not have, and it is why a retracted claim stops being returned
without anything being deleted.

`include_superseded: true` adds history to the answer without changing the
answer. Each returned fact of a relation declared single-valued gains
`superseded`: the facts that used to hold that value for the same subject,
newest retirement first, as `{fact_id, fact, value, valid_from, retired_at,
retired_on}`. `retired_at` is the unix second the value stopped being true and
`retired_on` the same instant as a UTC date. At most 20 per fact, with
`superseded_omitted` counting the rest. The retired facts are not candidates:
they take no slot in `top_k` and are never ranked. A fact of an undeclared
relation gains nothing. It is refused together with `as_of` or `known_at`,
which already answer the past.

**`query_memory` has no entity scoping.** `about` filters by entity where
supported; there is no parameter that restricts a read to one subject the way
`trace_cause` does. Callers filter on fact text today.

### `trace_cause`

| | |
|---|---|
| required | `scope`, `subject` |
| optional | `direction` (`"both"`), `max_hops` (3) |

Walks `causal_hint` edges from a subject. `direction` is **`upstream`**
(what led here), **`downstream`** (what this led to) or **`both`**; anything
else is refused with the valid set named. Orientation is folded:
`(A) -[led_to]-> (B)` and `(B) -[caused_by]-> (A)` are the same claim and
traverse identically.

The return is `{matched, causes, effects, contradictions}` — the entities the
subject anchored on, the chains running into them, the chains running out,
and anything explicitly recorded as contradicting one. An empty result is a
real answer: it means nobody asserted a cause, not that there isn't one.

Worth knowing before relying on it: in the author's live store 12 of 2,035
facts carry a causal hint, and the longest chain is 3. **Depth is not the
constraint; density is.** A store whose facts do not state causes will get
little from this however many hops you allow.

### `record_recall_save`

| | |
|---|---|
| required | `scope`, `fact_id`, `note` |

Records that a recalled fact saved work. It refuses a `fact_id` no read ever
returned, so it cannot be used to manufacture evidence that memory helped.

### `get_audit_log`

| | |
|---|---|
| required | `scope` |
| optional | `since` |

Every mutation, hash-chained.

### `declare_relation`

| | |
|---|---|
| required | `scope`, `relation_type` |
| optional | `cardinality` (`"single"`) |

Declares how many values a relation holds per subject in one scope:
`"single"` or `"multi"`. It is what makes a changed value retire the old one;
see *What a write retires* under `write_episode`. An undeclared relation is
multi-valued, which is what every relation was before this tool existed.

The subject is a fact's `source` and the value its `target`: one live
`employed_by` fact per person, not one per company. **A relation written in
either direction is not eligible.** `married_to` has no fixed subject end, so
`Alice married_to Bob` and `Carol married_to Alice` are two subjects and
neither retires the other. Declare `single` only for a relation always
written subject first.

It returns `{declared, relation_type, cardinality, declared_by, declared_at,
unchanged}`. `declared_by` is the server's own agent id, not something the
caller passes. Three outcomes are not a new declaration:

- **Repeated.** The same value again is a no-op: `unchanged: true`, and the
  original declarer is kept.
- **Conflicting.** The other value is refused with `declared: false` and
  `existing` naming who declared it and when. No tool changes a declaration:
  flipping one changes what every later write retires. An operator can
  revoke it; see below.
- **Over conflicting data.** `single` is refused while any subject already
  holds more than one live value, with `conflicts` listing up to 20 subjects
  as `{subject, node_id, values: [{fact_id, value, fact, valid_from}]}` and
  `n_subjects` giving the true count. Nothing is retired on the caller's
  behalf, and there is not yet a tool that retires a single fact by id.

A new declaration writes a `relation_declared` entry to the audit log. A
repeat and a refusal write nothing.

Declaring is deliberate, and this tool is reachable from a prompt. It deletes
nothing - a retired fact stays readable through `as_of`, `include_superseded`
and the audit log - but a relation wrongly declared `single` will retire a
live value on the next write to it.

**Undoing one is an operator's command, not a tool:**

```bash
echo-memory --scope shared relation list
echo-memory --scope shared relation revoke employed_by
```

`revoke` returns the relation to undeclared and writes a `relation_revoked`
audit entry naming who revoked it, who had declared it and when. From then on
a new value no longer retires the old one. **It does not un-retire anything.**
Facts the declaration already retired stay retired: the store cannot tell a
value a wrong declaration retired from one a right declaration would have.
`relation list` counts them, the audit log names each, and writing a value
again makes it current. No MCP tool reaches `revoke`, because a tool that
revoked would be the refused flip in two calls.

It is not among the tools listed under *What the hosted endpoint serves*
below, and stays off that list until the hosted service registers it.

### `alias_relation`

| | |
|---|---|
| required | `scope`, `alias`, `canonical` |

Declares that relation name `alias` is another name for `canonical` in one
scope: the same slot. A single-valued key then reads through it, so once
`canonical` is declared `single` a new value written under either name
retires the live value under the other. Facts keep the name they were
written with; nothing is renamed.

It exists because writers rarely reuse a name for the same slot. #298
measured 0.190 on the maintainer's store, and the correction, the write
supersession is for, was the one that changed the name (`stale_on` then
`now_current_on`). `relation_hints` on a `write_episode` response is where a
writer sees the names a subject already carries; this is what it does about
one.

Cardinality is declared on the canonical. `declare_relation` refuses a name
that is an alias, naming its canonical, and this tool refuses an alias that
has a declaration of its own.

It returns `{declared, alias, canonical, declared_by, declared_at,
unchanged}`. Refused, with `declared: false` and nothing changed:

- **Conflicting.** `alias` already names a different canonical. `existing`
  says by whom and when. No tool changes an alias.
- **A chain.** `canonical` is itself an alias (the refusal names the name to
  use instead), or `alias` is already the canonical of other names. Every
  alias is one step from its canonical, so a reader never follows a chain.
- **Its own declaration.** `alias` is declared single or multi in its own
  right. An operator can revoke that first.
- **Over conflicting data.** `canonical` is single-valued and some subject
  would hold two live values of the joined slot. `conflicts` and
  `n_subjects` have `declare_relation`'s shape.

A new alias writes `relation_aliased` to the audit log. Undoing one is an
operator's command, with `declare_relation`'s reasoning and its limit: it
un-retires nothing.

```bash
echo-memory --scope shared relation aliases
echo-memory --scope shared relation unalias now_current_on
```

`unalias` writes `relation_unaliased`. A whole-scope erasure removes a
scope's aliases with its declarations. Not on the hosted endpoint, for the
reason `declare_relation` is not.

### `pending_documents` and `mark_ingested`

| | |
|---|---|
| `pending_documents` | optional `project` |
| `mark_ingested` | required `paths`; optional `session_id` |

**Not on the hosted endpoint**, and the reason is structural rather than a
gap: the queue they work on is filled by a hook on the caller's own machine,
and a hosted server cannot see that filesystem.

---

## What the hosted endpoint serves

```
POST https://api.echo-mem.com/mcp
Authorization: Bearer <key>
```

`write_episode`, `query_memory`, `trace_cause`, `record_recall_save` and
`get_audit_log`. The authority is `echo_cloud.tools.register()`, and
`echo-mem-web/lib/engine-manifest.json` mirrors it for the website's own guard.

A hosted key carries a `memories` argument for reading across several graphs on
one account. None of the other platform capabilities — machine-reported
outcomes, the agent registry, verification states, routing and budgeting,
knowledge exchange — has an HTTP route yet. `public/docs/integration.md` on the
website carries the per-capability table.

---

## Writing an agent against this

`docs/INTEGRATIONS.md` has worked examples for a support bot, a DevOps agent
and a booking agent, and the one rule that does not change between them.

Two things that are easy to get wrong and expensive to debug:

**Scope is a decision, not a default.** `shared` is what makes memory shared;
`solo` is per-agent. A team that writes everything to `solo` has N private
notebooks and will conclude the product does not work.

**Restatement is not duplication.** Writing the same claim twice keeps one
edge and reports `restated`. A test that writes the same fact twice and expects
two edges will fail on `edges_created[0]`, and the fix is to vary both the
subject and the text.
