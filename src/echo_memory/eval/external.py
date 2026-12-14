"""Published benchmarks, run through the real write and query path.

`eval` measures this store against itself, which is useful for A/B and
worthless for comparison: 219 cases generated from one person's own facts is
not a number anybody else can stand beside their own. Hosted memory products
publish LongMemEval and LoCoMo figures. This is the harness that puts Echo
Memory on the same corpora, so a claim about it can be checked by someone who
has never seen this store.

Two datasets, both obtained by the person running it rather than vendored here:

    locomo        ten very long two-person conversations, 5,882 dialogue turns,
                  1,986 questions whose gold answers cite the exact turns that
                  support them.
                  https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json

    longmemeval   500 questions, each with its own haystack of about 50 chat
                  sessions, 246,930 turns in total. The sessions holding the
                  answer are named in `answer_session_ids` and the individual
                  turns carrying it are flagged `has_answer`.
                  https://huggingface.co/datasets/xiaowu0162/longmemeval (file
                  `longmemeval_s`, 278MB)

The path is an argument for two reasons. Neither file is redistributable under
this repository's licence, and both are large enough that vendoring them would
be a hostile thing to do to a clone. `tests/fixtures/` holds a small synthetic
file in each schema so the harness itself can be tested without either
download.

**What is measured, and what is not.** All three corpora are published as QA
accuracy: a model reads what memory returned, writes an answer, and a second
model judges it. That is the number people quote. This harness calls no model
anywhere, so it does not produce that number and `accuracy` in its JSON is
null, with the reason beside it. What it produces is retrieval: whether the
turn holding the answer came back at all. Retrieval is a **ceiling on** QA
accuracy - a system that never surfaces the evidence cannot answer the
question - and it is not comparable to a published QA figure. Quoting it as one
would be dishonest in the specific way that is easy to get away with.

`answer_words@k` is the closest this can honestly get to accuracy without a
model, and its definition is doing all the work: the share of the gold answer's
own content words that appear anywhere in the returned facts. It undercounts
every answer that paraphrases the transcript, which in LoCoMo is most of them,
so it is a floor under what a reader could have written and not an accuracy
score. Questions whose gold answer has fewer than two content words are
excluded and counted, because a gold answer of "yes" or "2022" matches
somewhere in ten facts by chance.

**The input is raw dialogue, one fact per turn.** That deliberately skips the
step this product pushes to the calling agent, which is deciding what in a
conversation was worth remembering. So these numbers describe the store with
its extraction step removed, which is this architecture's worst case. See
docs/WRITE-COST.md for why that step lives where it does.

**Point it at a scratch database.** It writes real facts through the real code
path, so whatever it touches is indistinguishable from ordinary memory
afterwards. A full LongMemEval run writes 246,930 facts across 500 scopes and
takes hours; write throughput decays as the database grows, so budget
generously.

**It is safe to rerun.** A scope already holding exactly its expected number of
facts is scored without being rewritten, so a run killed at hour three resumes
rather than starting over.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import statistics
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

# Re-exported, not reimplemented: the integration tests catch
# external.WriteRefused and the CLI reports it, while the raise itself belongs
# with the write it guards.
from echo_memory.eval.backends.echo import WriteRefused  # noqa: F401

KS = (1, 5, 10, 20, 30)

# write_episode refuses a fact longer than MAX_STRING_LEN (4,000 characters) by
# RETURNING {"error": ...} rather than raising, so a caller that does not read
# the return value counts the refusal as a write. LongMemEval has long
# assistant turns and they are exactly the ones most likely to carry an answer,
# so they are split rather than dropped. The prefix ("the assistant said on
# <date>: ") is added after chunking, which is what the headroom is for.
MAX_FACT = 3500

#: What the embedding model can actually read. `all-MiniLM-L6-v2` truncates at
#: 256 word pieces, which is about 1,500 characters, and every other 384
#: dimension model in `KNOWN_384` is the same or smaller. MAX_FACT was chosen
#: for `write_episode`'s refusal limit and nothing has ever compared the two.
#:
#: They disagree by more than a factor of two, and the consequence is silent:
#: a 3,000 character turn is stored whole, embedded to its first ~1,500, and
#: the back half can never be retrieved by the vector channel because the
#: model never saw it. BEAM's turns are median 1,226 characters and p90 3,226,
#: so this is most of its long ones.
#:
#: 1,100 rather than 1,500: the chunker cuts at a paragraph or sentence
#: boundary and `embedding_text` prepends both entity names, so a chunk has to
#: leave room for both without pushing the tail past the window.
EMBED_WINDOW = 1100


def chunks(text: str, size: int = EMBED_WINDOW) -> list[str]:
    """Split on a paragraph or sentence boundary where there is one nearby, so
    a chunk is still something a reader could act on.

    The default is the EMBEDDING window, not `write_episode`'s refusal limit.
    Those are different numbers and chunking to the larger one stores text the
    vector channel can never retrieve: the model reads the first 256 word
    pieces and the rest is invisible to it.

    It also decides what a returned fact COSTS. BEAM at 30 facts returned
    65,729 characters, about 16,400 tokens, because a returned unit was a
    whole 2,200 character turn of which a line or two was relevant. Smaller
    units mean the same evidence at a fraction of the context.
    """
    if len(text) <= size:
        return [text]
    out = []
    while len(text) > size:
        window = text[:size]
        # The END of the boundary, not its start. Cutting at the index of ". "
        # drops the full stop into the gap between two chunks, which is how the
        # first version of this silently ate a character per split.
        candidates = [
            found + len(marker)
            for marker in ("\n\n", ". ")
            if (found := window.rfind(marker)) != -1
        ]
        cut = max(candidates, default=0)
        if cut < size // 2:
            # No sentence or paragraph boundary in the back half of the
            # window. Fall back to the last SPACE rather than to the window
            # edge: cutting mid word leaves half a token in each chunk, which
            # is a word neither the embedder nor BM25 can match. Latent until
            # the window shrank to the embedding limit and started landing
            # inside words.
            space = window.rfind(' ')
            cut = space + 1 if space > size // 2 else size
        out.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        out.append(text)
    return out


@dataclass(frozen=True)
class Turn:
    """One dialogue turn, as both a fact to write and a thing to score against.

    `key` is the turn's identity in the benchmark's own terms - LoCoMo's
    `dia_id`, LongMemEval's `session_id#index` - and it is what scoring
    compares a returned fact against, so it rides in the fact's `project`
    field.

    `node` is the entity the fact points at, and it is separate from `key`
    because it has to be unique within the scope and `key` is not: a
    LongMemEval haystack can list the same session id twice, and a long turn
    becomes several facts. Two facts sharing a target would supersede one
    another rather than coexist, because a fact is an edge keyed by (source,
    target, relation_type).

    `when` rides into the fact text on purpose. A sixth of LoCoMo and a third
    of LongMemEval is temporal reasoning, and a store that never recorded when
    something was said cannot answer those at any k.
    """

    key: str
    node: str
    session: str
    speaker: str
    when: str
    text: str

    @property
    def fact(self) -> str:
        return (
            f"{self.speaker} said on {self.when}: {self.text}" if self.when
            else f"{self.speaker} said: {self.text}"
        )


@dataclass(frozen=True)
class Question:
    """One scoreable question. `answer` is "" when the dataset supplies none."""

    question_id: str
    question: str
    category: str
    gold_turns: frozenset[str]
    gold_sessions: frozenset[str]
    answer: str = ""


@dataclass(frozen=True)
class Instance:
    """A haystack and the questions asked of it, which together are one scope.

    One scope per instance rather than one for the whole dataset, because that
    is what the benchmarks describe: a question is asked of its own history,
    not of every other question's history. It also makes a killed run
    resumable, since a finished scope can be recognised by its fact count.
    """

    instance_id: str
    prefix: str
    turns: tuple[Turn, ...]
    questions: tuple[Question, ...]

    @property
    def group_id(self) -> str:
        return f"{self.prefix}:{self.instance_id}"

    @property
    def sessions(self) -> dict[str, str]:
        """Which session each turn key belongs to.

        Built here from the turns rather than re-derived from the key at
        scoring time. The two datasets spell the relationship differently
        (`D1:3` against `session_id#index`) and a second copy of that
        derivation is a second thing that can go quietly wrong.
        """
        return {turn.key: turn.session for turn in self.turns}


def instances_in(path: str, limit: int = 0) -> Iterator[dict]:
    """Yield one top-level JSON object at a time, so only one is ever resident.

    Worth a modest amount and no more, and the measurement is here so nobody
    credits it with more: on longmemeval_s, `json.load` peaks at 0.92GB and
    this peaks at 0.56GB. The first full attempt was killed for memory at
    27,394 of 246,930 turns and this is NOT why. Python RSS during ingest is
    flat at 1.3GB across thousands of turns, so the pressure was elsewhere on
    the machine. What protects a long run is the resume check, not this.
    """
    with open(path) as handle:
        text = handle.read()
    decoder = json.JSONDecoder()
    at = text.index("[") + 1
    yielded = 0
    while True:
        while at < len(text) and text[at] in " \t\r\n,":
            at += 1
        if at >= len(text) or text[at] == "]":
            return
        instance, at = decoder.raw_decode(text, at)
        yield instance
        yielded += 1
        if limit and yielded >= limit:
            return


# The scope prefix each dataset writes under. `lme` rather than
# `longmemeval` so a scratch database half-filled by the standalone script this
# replaced still resumes instead of being ingested a second time under a new
# name.
PREFIXES = {"locomo": "locomo", "longmemeval": "lme", "beam": "beam"}

# Where the file comes from, so a missing path can say so instead of raising
# FileNotFoundError at whoever typed it. Recorded here rather than only in the
# docs because the CLI is where somebody finds out they do not have the corpus.
DATASET_URLS = {
    "locomo": "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json",
    "longmemeval": (
        "https://huggingface.co/datasets/xiaowu0162/longmemeval/resolve/main/longmemeval_s"
    ),
    # Parquet rather than a file this reads directly, so BENCHMARKS.md carries
    # the four lines that convert it. Named here anyway: the CLI is where
    # somebody finds out they do not have the corpus.
    "beam": "https://huggingface.co/datasets/Mohammadta/BEAM",
}


def scope_token(path: str) -> str:
    """Eight characters of the dataset file's digest, to key its scopes on.

    Every one of these corpora numbers its instances **within a file**, and
    every one of them ships more than one file:

    - BEAM restarts `conversation_id` at 1 in each of 128K, 500K, 1M and 10M
    - LongMemEval publishes `_s`, `_m` and `_oracle` carrying the SAME
      `question_id` over haystacks of very different sizes
    - LoCoMo's `sample_id` is unique inside `locomo10.json` and says nothing
      about any other file

    So an instance id alone is not a scope. Without this, a run over one file
    overwrites the scopes of a run over another, and two runs at the same time
    fight over the same `group_id` and corrupt each other's haystacks.

    Both happened on 2026-11-08, on BEAM. The symptom was a re-run reporting
    "0 already present" for twenty scopes that had finished an hour earlier.
    **Nothing raises.** A haystack half overwritten by another file scores as
    a retrieval failure and reads as a result, which is the worst shape a
    benchmark bug can take: it produces a number rather than an error.

    The digest rather than the filename, because a file renamed is the same
    corpus and a file edited is not, and that is exactly the distinction a
    scope needs. It keeps the dataset prefix, which `foreign_facts` matches on
    to refuse to run against a real store.
    """
    return fingerprint(path)[1][:8]


LOCOMO_CATEGORIES = {
    1: "multi hop", 2: "temporal", 3: "open domain",
    4: "single hop", 5: "adversarial",
}


def _locomo_session_keys(conversation: dict) -> list[str]:
    return sorted(
        (k for k in conversation if k.startswith("session_") and not k.endswith("date_time")),
        key=lambda k: int(k.split("_")[1]),
    )


def check_flags(dataset: str, per_type: int) -> None:
    """Reject a combination that cannot mean anything, before anything costs
    time. The CLI calls this before loading the embedding model, which is 6
    seconds, and the loader calls it too so no caller can skip it.

    `per_type` on LoCoMo is rejected rather than ignored: every conversation
    carries questions of all five categories, so there is no per-type prefix to
    take, and a flag that silently did nothing would be read as one that worked.
    """
    if per_type and dataset == "locomo":
        raise ValueError(
            "--per-type is a LongMemEval flag: each LoCoMo conversation already "
            "carries all five question categories, so stratifying by type would "
            "mean dropping questions rather than choosing instances"
        )


def load_locomo(path: str, limit: int = 0, per_type: int = 0) -> Iterator[Instance]:
    """One instance per conversation, one question per `qa` entry."""
    check_flags("locomo", per_type)
    token = scope_token(path)
    for sample in instances_in(path, limit):
        conversation = sample["conversation"]
        turns: list[Turn] = []
        for key in _locomo_session_keys(conversation):
            when = conversation.get(f"{key}_date_time", "")
            for turn in conversation[key]:
                text = (turn.get("text") or "").strip()
                dia = turn.get("dia_id") or ""
                if not text or not dia:
                    continue
                # "D1:3" is turn 3 of session 1, which is how a returned turn
                # is mapped back to a session for session-level recall.
                turns.append(Turn(
                    key=dia, node=dia, session=dia.split(":")[0],
                    speaker=turn.get("speaker") or "someone", when=when, text=text,
                ))
        questions = []
        for index, question in enumerate(sample.get("qa", [])):
            gold = {str(e) for e in (question.get("evidence") or [])}
            if not gold:
                # Four of LoCoMo's questions cite no turn. A question with no
                # gold cannot be scored either way, and counting it as a miss
                # would quietly deflate every number here.
                continue
            # Adversarial questions carry `adversarial_answer` instead of
            # `answer`: the right response is that the transcript does not say.
            # That is a QA property, not a retrieval one, so the cited turn is
            # still scored and the answer field is left empty.
            answer = question.get("answer")
            questions.append(Question(
                question_id=f"{sample['sample_id']}#{index}",
                question=question["question"],
                category=LOCOMO_CATEGORIES.get(question.get("category"),
                                               str(question.get("category"))),
                gold_turns=frozenset(gold),
                gold_sessions=frozenset(g.split(":")[0] for g in gold),
                answer="" if answer is None else str(answer),
            ))
        yield Instance(
            instance_id=f'{token}-{sample["sample_id"]}', prefix=PREFIXES["locomo"],
            turns=tuple(turns), questions=tuple(questions),
        )


def load_longmemeval(path: str, limit: int = 0, per_type: int = 0) -> Iterator[Instance]:
    """One instance per question, each with its own haystack.

    **Never report a prefix.** The file is ordered by question type: the first
    70 instances are all single-session-user, the easiest category, and the
    last are not. `limit` exists for smoke tests only. `per_type` takes the
    first N of each of the six types, which is what a partial run has to be if
    its numbers are going to mean anything.
    """
    token = scope_token(path)
    taken: dict[str, int] = {}
    for instance in instances_in(path, 0 if per_type else limit):
        kind = instance.get("question_type") or "unknown"
        if per_type:
            if taken.get(kind, 0) >= per_type:
                continue
            taken[kind] = taken.get(kind, 0) + 1
        dates = instance.get("haystack_dates") or []
        ids = instance["haystack_session_ids"]
        turns: list[Turn] = []
        gold_turns: set[str] = set()
        for position, (session_id, session) in enumerate(
            zip(ids, instance["haystack_sessions"])
        ):
            when = dates[position] if position < len(dates) else ""
            for index, turn in enumerate(session):
                content = (turn.get("content") or "").strip()
                if not content:
                    continue
                key = f"{session_id}#{index}"
                if turn.get("has_answer"):
                    gold_turns.add(key)
                role = turn.get("role") or "speaker"
                for part, piece in enumerate(chunks(content)):
                    turns.append(Turn(
                        key=key, node=f"turn {position}.{index}.{part}",
                        session=str(session_id), speaker=role, when=when, text=piece,
                    ))
        answer = instance.get("answer")
        question = Question(
            question_id=str(instance["question_id"]),
            question=instance["question"],
            category=kind,
            gold_turns=frozenset(gold_turns),
            gold_sessions=frozenset(str(s) for s in instance.get("answer_session_ids") or []),
            answer="" if answer is None else str(answer),
        )
        yield Instance(
            instance_id=f'{token}-{instance["question_id"]}', prefix=PREFIXES["longmemeval"],
            turns=tuple(turns), questions=(question,),
        )


# BEAM spells its gold evidence three ways depending on the ability: a flat
# list of chat ids, a mapping whose values are lists of them, or nothing at
# all. Nothing at all is not an omission - abstention questions are
# unanswerable on purpose, and there is no turn to retrieve.
def _beam_gold(question: dict) -> set[str]:
    source = question.get("source_chat_ids")
    if source is None:
        # contradiction_resolution and friends name them here instead, as
        # strings like "chat_id: 58".
        refs = question.get("conversation_references") or question.get(
            "conversation_reference"
        )
        if isinstance(refs, str):
            refs = [refs]
        source = refs or []
    ids: set[str] = set()
    if isinstance(source, dict):
        # {"first_statement": [58], "second_statement": [24]} and the other
        # shapes of the same idea. The keys name what each id is FOR, which is
        # worth nothing to retrieval scoring and everything to a reader of the
        # dataset, so they are dropped here and not earlier.
        values: list = []
        for value in source.values():
            values.extend(value if isinstance(value, list) else [value])
        source = values
    for item in source or []:
        if isinstance(item, int):
            ids.add(str(item))
        elif isinstance(item, str):
            found = re.findall(r"\d+", item)
            ids.update(found)
    return ids


#: Where each ability keeps its gold answer. Ten abilities, four different
#: field names, and two that have none at all - instruction_following and
#: preference_following are scored on whether a response COMPLIES rather than
#: on what it says, so the rubric is the gold.
BEAM_ANSWER_FIELDS = ("answer", "ideal_answer", "ideal_response", "ideal_summary")


def _beam_answer(question: dict) -> str:
    for name in BEAM_ANSWER_FIELDS:
        value = question.get(name)
        if value:
            return str(value)
    rubric = question.get("rubric") or []
    return "; ".join(str(r) for r in rubric)


def _beam_text(content: str) -> str:
    """The message, without the generator's own index marker.

    Every first message of a session ends with `->-> 1,1`, which is BEAM's
    bookkeeping rather than something a person said. Left in, it becomes part
    of a stored fact and part of what a judge reads.
    """
    return re.sub(r"\s*->->\s*[\d,]+\s*$", "", content).strip()


def _plan_order(name: str) -> tuple[int, str]:
    """`plan-10` sorts after `plan-9`, which a lexical sort gets wrong.

    Ordering matters because it decides the order facts are written in, and a
    conversation read out of order is a different conversation to anything
    that reasons about event ordering - which is one of the ten abilities.
    """
    digits = re.findall(r"\d+", name)
    return (int(digits[-1]) if digits else 0, name)


def _beam_sessions(chat) -> list[list[dict]]:
    """Both published shapes of `chat`, flattened to sessions of messages.

    BEAM at 128K, 500K and 1M publishes a session as a list of messages.
    BEAM-10M is a separate dataset and nests two levels deeper: a session is a
    mapping of `plan-N` to a list of batches, and a batch is
    `{batch_number, time_anchor, turns}` where `turns` is a list of LISTS of
    messages.

    Normalised here rather than in two loaders, because everything after this
    point - the chunking, the keys, the anchors, the gold intersection - is
    identical and a second copy of it is a second thing to get wrong. The
    batch's own `time_anchor` is pushed onto any message that lacks one, since
    at 10M that is where the date lives.
    """
    sessions: list[list[dict]] = []
    for entry in chat or []:
        if isinstance(entry, list):
            sessions.append([m for m in entry if isinstance(m, dict)])
            continue
        if not isinstance(entry, dict):
            continue
        messages: list[dict] = []
        for plan in sorted(entry, key=_plan_order):
            for batch in entry.get(plan) or []:
                if not isinstance(batch, dict):
                    continue
                anchor = batch.get("time_anchor")
                for group in batch.get("turns") or []:
                    for message in (group if isinstance(group, list) else [group]):
                        if not isinstance(message, dict):
                            continue
                        if anchor and not message.get("time_anchor"):
                            message = {**message, "time_anchor": anchor}
                        messages.append(message)
        if messages:
            sessions.append(messages)
    return sessions


def load_beam(path: str, limit: int = 0, per_type: int = 0) -> Iterator[Instance]:
    """BEAM, as a JSON array or JSONL of the rows published on HuggingFace.

    Four scales - 128K, 500K, 1M and 10M tokens - of 100 conversations and
    2,000 human-validated questions over ten memory abilities. It is the only
    one of the three corpora here whose questions were written by people
    rather than derived from their own answers, and the only one that reaches
    a scale where this store's lack of consolidation is the thing being
    measured rather than a caveat.

    Two structural differences from LoCoMo and LongMemEval, both of which the
    loader has to absorb rather than hide:

    **`probing_questions` is a Python repr, not JSON.** Single quoted, so
    `json.loads` raises on every row. `ast.literal_eval` reads it, and is
    safe on a literal in a way `eval` is not.

    **`chat` has two shapes.** The 10M split is a separate dataset and nests
    two levels deeper, a session being a mapping of `plan-N` to batches of
    turn groups. `_beam_sessions` normalises both.

    **The time anchor is on the first message of a session and nowhere else.**
    Carried forward here, because `when` rides into every fact's text and a
    tenth of this benchmark is temporal reasoning. Without it, only the first
    message of each session would carry a date and the ability BEAM measures
    most directly would be unanswerable for a reason that is ours.
    """
    check_flags("beam", per_type)
    token = scope_token(path)
    for row in instances_in(path, limit):
        conversation_id = f"{token}-{row.get('conversation_id', '')}"
        turns: list[Turn] = []
        for position, session in enumerate(_beam_sessions(row.get("chat")), start=1):
            anchor = ""
            for message in session:
                # Sticky: each message inherits the last anchor seen in its
                # own session, and sessions do not inherit from each other.
                anchor = message.get("time_anchor") or anchor
                text = _beam_text(message.get("content") or "")
                if not text:
                    continue
                key = str(message.get("id"))
                # Split like the other two loaders: write_episode refuses a
                # fact over MAX_FACT characters, and BEAM's assistant turns go
                # well past it. Every piece keeps the same `key`, which is what
                # gold cites, and gets its own `node`, because two facts
                # sharing a target would supersede one another rather than
                # coexist.
                for part, piece in enumerate(chunks(text)):
                    turns.append(Turn(
                        key=key,
                        node=f"turn-{key}.{part}",
                        session=f"session-{position}",
                        speaker=str(message.get("role") or "user"),
                        when=anchor,
                        text=piece,
                    ))

        raw = row.get("probing_questions") or "{}"
        abilities = ast.literal_eval(raw) if isinstance(raw, str) else raw
        by_key = {turn.key: turn.session for turn in turns}
        questions = []
        for ability, asked in sorted(abilities.items()):
            for index, question in enumerate(asked or []):
                gold = _beam_gold(question)
                # Kept even when gold is empty, which LoCoMo's loader drops.
                # There it means a question nobody wrote evidence for; here it
                # means abstention, an ability BEAM measures on purpose and
                # the one a memory store should be best at. score_question
                # records its turn-keyed metrics as None rather than as a
                # miss.
                questions.append(Question(
                    question_id=f"{conversation_id}:{ability}:{index}",
                    question=str(question.get("question") or ""),
                    category=ability,
                    gold_turns=frozenset(gold & by_key.keys()),
                    gold_sessions=frozenset(
                        by_key[k] for k in gold if k in by_key
                    ),
                    answer=_beam_answer(question),
                ))

        if turns and questions:
            yield Instance(
                instance_id=conversation_id,
                prefix=PREFIXES["beam"],
                turns=tuple(turns),
                questions=tuple(questions),
            )


DATASETS: dict[str, Callable[..., Iterator[Instance]]] = {
    "locomo": load_locomo,
    "longmemeval": load_longmemeval,
    "beam": load_beam,
}

# Everything a benchmark question is likely to contain that says nothing about
# whether the answer came back. Deliberately short: a longer list would start
# removing words that carry the answer ("first", "no").
STOPWORDS = frozenset([
    'a', 'an', 'the', 'and', 'or', 'but', 'if', 'of', 'in', 'on', 'at', 'to', 'for', 'from',
    'by', 'with', 'about', 'as', 'is', 'are', 'was', 'were', 'be', 'been', 'being', 'do',
    'does', 'did', 'have', 'has', 'had', 'will', 'would', 'can', 'could', 'should', 'it',
    'its', 'this', 'that', 'these', 'those', 'he', 'she', 'they', 'them', 'his', 'her',
    'their', 'there', 'here', 'what', 'when', 'where', 'who', 'whom', 'which', 'how', 'why',
])

ANSWER_MIN_WORDS = 2


def content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS}


def source_turns(result: dict) -> frozenset[str]:
    """Which turns a single returned result came from. Possibly several.

    One key per result was the wrong shape, and it was wrong in OUR FAVOUR,
    which is why it is being changed before any number is published.

    Echo Memory stores one turn per fact, so one key is all there is, and
    `provenance.project` carries it. Zep does not: a fact its model derived
    from three turns comes back with `episode_uuids` naming all three, and
    crediting it to one of them would score the other two as misses on a
    system that genuinely surfaced them. Mem0 sits in between, carrying one
    `turn_key` through extraction even for a memory synthesised from several
    turns, which is a limit of Mem0 rather than of this scoring.

    So a backend may supply `provenance.projects`, a collection, and
    `provenance.project` stays the single-key form every existing caller and
    the whole Echo Memory path already uses.
    """
    provenance = result.get("provenance") or {}
    many = provenance.get("projects")
    if many:
        return frozenset(key for key in many if key)
    one = provenance.get("project") or ""
    return frozenset({one}) if one else frozenset()


def score_question(
    question: Question, returned: list[dict], sessions: dict[str, str],
    *, attributed: bool = True, keep_facts: bool = False,
) -> dict:
    """One row of results for one question, from what retrieval returned.

    `returned` is a backend's result list in rank order. The turn a fact came
    from is read out of its provenance, which is where ingest put it.

    `attributed=False` for a backend that cannot say which turn a result came
    from, which is every system that stores something a model DERIVED from the
    turns rather than the turns themselves. The turn-keyed metrics are then
    recorded as None, not 0.0.

    That distinction is the whole reason this parameter exists. Scoring an
    unanswerable attribution as a miss would report 0.0 for a competitor that
    retrieved exactly the right content and merely could not name its source
    turn - understating it, in our favour, in the one direction a reader of our
    own benchmark has most reason to suspect. None is not a worse number; it is
    the absence of one, and `means` drops it rather than averaging it in.
    `answer_words@k` is computed from the returned TEXT and stays comparable
    across every backend.
    """
    keysets = [source_turns(f) for f in returned]
    text = " ".join(f.get("fact") or "" for f in returned)
    wanted = content_words(question.answer) if question.answer else set()
    # A question with no gold turn cannot be scored on turn-keyed metrics, and
    # scoring it as a miss would be a number about the question rather than
    # about retrieval. LoCoMo's loader drops its four such questions; BEAM's
    # abstention ability is 10% of the benchmark BY DESIGN - the right answer
    # is that the transcript does not say, so there is nothing to retrieve and
    # nothing retrieval could have done better.
    #
    # Same mechanism as an unattributable backend: None, which `means` drops
    # rather than averaging in. The judged pass still scores these, which is
    # where an abstention question is answerable at all.
    if not question.gold_turns:
        attributed = False
    first = next(
        (i + 1 for i, keys in enumerate(keysets) if keys & question.gold_turns), None
    )
    row: dict = {
        "question_id": question.question_id,
        "category": question.category,
        "rr": (1 / first if first else 0.0) if attributed else None,
        "answer_scoreable": len(wanted) >= ANSWER_MIN_WORDS,
        "attributed": attributed,
    }
    for k in KS:
        top = keysets[:k]
        found = set().union(*top) & question.gold_turns if top else set()
        if not attributed:
            row[f"recall@{k}"] = None
            row[f"full_recall@{k}"] = None
            row[f"hit@{k}"] = None
            row[f"session@{k}"] = None
            if row["answer_scoreable"]:
                words = content_words(" ".join(f.get("fact") or "" for f in returned[:k]))
                row[f"answer_words@{k}"] = len(wanted & words) / len(wanted)
            continue
        row[f"recall@{k}"] = len(found) / len(question.gold_turns) if question.gold_turns else 0.0
        # All of them or nothing. recall@k gives a third of the credit for a
        # third of the evidence, which is the right measure of retrieval and
        # the wrong one of whether the question could be answered: a question
        # citing three turns needs three. On LoCoMo multihop, which cites 3.13
        # turns a question, recall@10 read 0.361 while every cited turn was in
        # the top 10 for 0.142 of them. For a question citing one turn this is
        # hit@k exactly, so it moves nothing where there was nothing to hide.
        #
        # Compared as sets rather than as recall == 1.0, so it does not lean
        # on a float division coming out exact.
        row[f"full_recall@{k}"] = 1.0 if found == question.gold_turns else 0.0
        row[f"hit@{k}"] = 1.0 if found else 0.0
        # Looked up, never re-derived from the key: the datasets spell the
        # turn-to-session relationship differently and one copy of that is
        # enough. A key the map has never heard of matches no gold session,
        # which is the right answer rather than a guess.
        in_sessions = {sessions.get(key, "") for keys in top for key in keys}
        row[f"session@{k}"] = (
            len(in_sessions & question.gold_sessions) / len(question.gold_sessions)
            if question.gold_sessions else 0.0
        )
        if row["answer_scoreable"]:
            words = content_words(" ".join(f.get("fact") or "" for f in returned[:k]))
            row[f"answer_words@{k}"] = len(wanted & words) / len(wanted)
    row["returned"] = len(returned)
    row["chars"] = len(text)
    # How much of what came back could be scored at all. Attribution is not
    # all-or-nothing per BACKEND, only per result: Mem0 carries a turn key
    # through extraction for a memory derived from one turn, and cannot for one
    # it synthesised from several - it has `replaced_by` and `synthesized`
    # fields for exactly that case. A system whose answers are half
    # unattributable has half its recall silently scored as a miss, so the
    # share is reported rather than left for a reader to assume it was 1.0.
    row["attribution_rate"] = (
        sum(1 for keys in keysets if keys) / len(keysets) if keysets else None
    )
    if keep_facts:
        # The retrieved text itself, so the judged QA pass is a separate,
        # re-runnable pass over saved results rather than something welded
        # into the run. A LoCoMo run against a hosted backend is hours of
        # billed ingestion; changing the judge, or adding a second one, must
        # not mean paying for that again. Also means both judges score the
        # identical returned set, which is what makes their agreement mean
        # anything.
        row["facts"] = [f.get("fact") or "" for f in returned]
        row["gold_answer"] = question.answer
        row["question"] = question.question
    return row


def already_ingested(conn, group_id: str, expected: int) -> bool:
    """Has this scope been fully written by an earlier attempt?

    A full LongMemEval run is several hours and the first one was killed near
    its end, losing everything. Each instance is a self-contained scope, so a
    rerun can skip the ones that finished. The count has to match exactly: a
    scope interrupted midway is rewritten rather than trusted, because a
    partial haystack would score as a retrieval failure and look like a result.
    """
    row = conn.execute(
        "SELECT count(*) FROM public.fact_embedding WHERE group_id = %s", (group_id,)
    ).fetchone()
    return bool(row) and row[0] == expected


def foreign_facts(conn, prefix: str) -> int:
    """How many facts this database holds outside the benchmark's own scopes.

    The guard exists because the mistake is unrecoverable in practice. A full
    LongMemEval run writes 246,930 facts through the ordinary write path, so
    pointing it at a real store leaves 246,930 pieces of somebody's chat
    history indistinguishable from their memory, and no undo.
    """
    row = conn.execute(
        "SELECT count(*) FROM public.fact_embedding WHERE group_id NOT LIKE %s",
        (f"{prefix}:%",),
    ).fetchone()
    return row[0] if row else 0


# The one implementation of both lives in the Echo Memory backend now. These
# are re-exported rather than reimplemented: a second copy of the ingest
# contract is a copy that goes out of sync, and the assume-new assertions in it
# are the kind of subtlety that was already found the hard way twice (see
# EchoBackend.ingest).
def _echo(conn, embedder, agent_id: str = "external-benchmark"):
    from echo_memory.eval.backends.echo import EchoBackend

    return EchoBackend(conn, embedder, agent_id=agent_id)


def ingest(
    conn,
    instance: Instance,
    embedder,
    agent_id: str = "external-benchmark",
    progress: Callable[[str], None] | None = None,
) -> int:
    """Echo Memory's ingest. See EchoBackend.ingest, which is this."""
    return _echo(conn, embedder, agent_id).ingest(instance, progress=progress)


@dataclass
class Run:
    """Everything a result needs to be checkable by someone who was not there."""

    dataset: str
    path: str
    top_k: int
    #: Which system produced these numbers. A results file that does not say is
    #: useless the moment there is more than one.
    backend: str = "echo-mem"
    #: Whether a result could be traced to its source turn. False means the
    #: turn-keyed metrics in `rows` are null rather than zero; see
    #: ATTRIBUTION_UNAVAILABLE.
    attributed: bool = True
    rows: list[dict] = field(default_factory=list)
    instances: int = 0
    turns_written: int = 0
    scopes_resumed: int = 0
    seconds: float = 0.0
    dataset_bytes: int = 0
    dataset_sha256: str = ""


def fingerprint(path: str) -> tuple[int, str]:
    """Size and sha256 of the dataset file.

    A benchmark result that does not say which file it ran against cannot be
    reproduced, and both of these datasets have more than one file and more
    than one revision.
    """
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()


def run_backend(
    backend,
    dataset: str,
    path: str,
    *,
    limit: int = 0,
    per_type: int = 0,
    top_k: int = max(KS),
    results_path: str = "",
    progress: Callable[[str], None] | None = None,
) -> Run:
    """Ingest and score one instance at a time, against any backend.

    Not two passes. Each instance is a self-contained haystack, so nothing is
    lost by finishing with it before reading the next, and two things are
    gained: peak memory is one haystack, and a run that dies at hour three has
    scored everything it ingested instead of nothing. That mattered for one
    system and matters more for four, since a LongMemEval run against a hosted
    competitor is both slow and billed.

    `backend.check()` runs BEFORE anything is ingested. A four system run that
    dies on the fourth because its key was never set has wasted the first
    three, and with Mem0 and Zep calling a model per write, wasted them
    expensively.
    """
    load = DATASETS[dataset]
    size, digest = fingerprint(path)
    backend.check()
    attributed = bool(getattr(backend, "attributes_results", True))
    out = Run(dataset=dataset, path=path, top_k=top_k,
              dataset_bytes=size, dataset_sha256=digest,
              backend=getattr(backend, "name", "unknown"),
              attributed=attributed)
    started = time.time()
    for instance in load(path, limit=limit, per_type=per_type):
        if backend.already_ingested(instance.group_id, len(instance.turns)):
            out.scopes_resumed += 1
        else:
            # A scope holding SOME of this instance is the interrupted case
            # the resume check describes, and it has to be emptied before it
            # can be rewritten: writing a turn that is already there returns
            # "unchanged", which ingest raises on. Without this, a killed run
            # could not be resumed at all - it died on the first instance it
            # had partly finished.
            clear = getattr(backend, "clear", None)
            if clear is not None:
                clear(instance.group_id)
            out.turns_written += backend.ingest(instance, progress=progress)
            # Before the first question, not after the last instance. An async
            # backend has queued work and querying now scores an empty store.
            backend.settle(instance.group_id, len(instance.turns), progress)
        sessions = instance.sessions
        for question in instance.questions:
            found = backend.query(instance.group_id, question.question, top_k)
            row = score_question(
                question, found, sessions, attributed=attributed,
                # Only into the file. Keeping the text on every row in memory
                # for a 1,986 question corpus buys nothing, since `means`
                # never reads it.
                keep_facts=bool(results_path),
            )
            if results_path:
                # Appended as it happens, so a killed run keeps what it scored.
                with open(results_path, "a") as handle:
                    handle.write(json.dumps(row) + "\n")
            # Dropped from the in-memory row AFTER the file has it. `means`
            # never reads the text, and holding 1,986 questions' worth of
            # retrieved facts for the whole run is megabytes for nothing.
            out.rows.append(
                {k: v for k, v in row.items()
                 if k not in ("facts", "gold_answer", "question")}
            )
        out.instances += 1
        if progress:
            progress(
                f"  {out.instances} scopes, {len(out.rows):,} questions scored, "
                f"{out.turns_written:,} turns written, {out.scopes_resumed} already present"
            )
    out.seconds = time.time() - started
    return out


def run(
    conn,
    dataset: str,
    path: str,
    embedder,
    **kwargs,
) -> Run:
    """Echo Memory against a dataset. The signature every existing caller uses.

    Kept because the CLI and the integration tests call it, and because "run
    the benchmark" meaning "run it against this project" is the right default.
    Pass a backend to `run_backend` for anything else.
    """
    from echo_memory.eval.backends.echo import EchoBackend

    return run_backend(EchoBackend(conn, embedder), dataset, path, **kwargs)


ATTRIBUTION_UNAVAILABLE = (
    "this backend stores what a model derived from the turns rather than the "
    "turns, so a result cannot be traced to the turn it came from. The "
    "turn-keyed metrics (MRR, recall@k, full_recall@k, hit@k, session@k) are "
    "not computable and are null rather than zero: a zero would report it as "
    "having retrieved nothing, when what is missing is the attribution, not "
    "the content. "
    "answer_words@k is computed from the returned text and stays comparable."
)

ACCURACY_UNAVAILABLE = (
    "both benchmarks define accuracy as model-judged QA over what memory "
    "returned; this harness calls no model, so it reports retrieval only. "
    "Retrieval is a ceiling on accuracy, not a substitute for it."
)


#: Why a number from one backend may not be comparable to a number from
#: another, recorded per run rather than per docstring.
#:
#: graphify's memory harness states the rule this fails: one model in every
#: LLM role, with competing systems self-hosted behind a proxy so their calls
#: use that model too. We do not do that. `backends/mem0.py` talks to Mem0's
#: hosted service on whatever model Mem0 chooses, Zep likewise, while the echo
#: backend calls no model at all and embeds locally with MiniLM. The retrieval
#: quality of those runs is therefore not like-for-like, and the difference
#: runs in BOTH directions: a hosted service brings a model we are not paying
#: for, and it also brings an embedder we did not pick.
#:
#: This lives in the emitted JSON instead of in a comment because a caveat
#: that only a maintainer reads is the guard this project has twice written
#: down as useless - four licence guards passed while the README sold the
#: wrong terms for eight days. A number copied out of this file now carries
#: the reason it cannot be put in a table beside another vendor's.
_HOSTED_BACKEND_CONFOUND = (
    "this backend runs as a hosted service on a model and an embedder it "
    "chooses, while the echo backend calls no model and embeds locally. "
    "Quality is not like-for-like and the gap runs both ways; cost is the "
    "only axis these runs compare directly."
)

#: Backends that reach a vendor's own deployment. Keyed by the name `Run`
#: carries, so a new hosted backend that forgets to join this set is visible
#: in the one place anybody reads: the run it publishes.
HOSTED_BACKENDS = frozenset({"mem0", "zep", "cognee", "letta"})


def comparability(backend: str) -> str | None:
    """The caveat for this backend's run, or None when there is none."""
    return _HOSTED_BACKEND_CONFOUND if backend in HOSTED_BACKENDS else None


def means(rows: list[dict]) -> dict:
    """Every metric averaged over the rows that could carry it.

    `answer_words@k` averages over the scoreable subset only, and the subset
    size is reported beside it: a question whose gold answer is "yes" has
    fewer than two content words and would match by chance.
    """
    if not rows:
        return {}
    scoreable = [r for r in rows if r["answer_scoreable"]]

    def over(metric: str):
        """The mean over rows that actually carry this metric, or None.

        A backend that cannot attribute a result to a source turn records None
        for the turn-keyed metrics rather than 0.0, so averaging has to drop
        them. `statistics.mean` over a list holding None raises; silently
        coercing to 0.0 would be the exact dishonesty that None exists to
        avoid, by reporting a competitor as having retrieved nothing.
        """
        values = [r[metric] for r in rows if r.get(metric) is not None]
        return statistics.mean(values) if values else None

    out: dict = {"n": len(rows), "MRR": over("rr")}
    # Said out loud rather than left to be inferred from a column of nulls.
    out["attributed"] = all(r.get("attributed", True) for r in rows)
    if not out["attributed"]:
        out["attribution_unavailable"] = ATTRIBUTION_UNAVAILABLE
    for k in KS:
        for metric in ("recall", "full_recall", "hit", "session"):
            out[f"{metric}@{k}"] = over(f"{metric}@{k}")
    out["answer_scoreable"] = len(scoreable)
    if scoreable:
        for k in KS:
            out[f"answer_words@{k}"] = statistics.mean(r[f"answer_words@{k}"] for r in scoreable)
    out["mean_facts_returned"] = statistics.mean(r["returned"] for r in rows)
    # Beside every turn-keyed number, so a low recall can be told apart from a
    # recall that was never measurable.
    out["attribution_rate"] = over("attribution_rate")
    # What the answer cost, beside whether it was right. A configuration that
    # finds everything by returning everything is not better, and this is the
    # number that says so; `eval` reports the same thing as tokens.
    out["mean_chars_returned"] = statistics.mean(r["chars"] for r in rows)
    return out


def report(out: Run) -> dict:
    """The machine-readable result. Stable keys, so two runs can be diffed."""
    categories = sorted({r["category"] for r in out.rows if r["category"]})
    return {
        # FIRST, because the moment there is more than one backend a result
        # that does not say which system produced it is not a result. The Run
        # carried this and report() did not emit it, so the first zep run
        # printed `backend: None` beside its numbers.
        "backend": out.backend,
        "attributed": out.attributed,
        "dataset": out.dataset,
        "dataset_path": out.path,
        "dataset_bytes": out.dataset_bytes,
        "dataset_sha256": out.dataset_sha256,
        "generated": datetime.now(UTC).isoformat(timespec="seconds"),
        "top_k": out.top_k,
        "ks": list(KS),
        "instances": out.instances,
        "turns_written": out.turns_written,
        "scopes_resumed": out.scopes_resumed,
        "seconds": round(out.seconds, 1),
        "measures": "retrieval",
        "accuracy": None,
        "accuracy_unavailable_because": ACCURACY_UNAVAILABLE,
        "comparable_to_other_backends": comparability(out.backend) is None,
        "not_comparable_because": comparability(out.backend),
        "overall": means(out.rows),
        "by_category": {
            c: means([r for r in out.rows if r["category"] == c]) for c in categories
        },
    }


def render(out: Run) -> str:
    """The readable summary. Same numbers as the JSON, never recomputed
    differently: both read `means`."""
    if not out.rows:
        return "no questions scored: check the dataset path and that it holds gold evidence\n"

    def cell(value, width: int) -> str:
        """A number, or a dash where there is honestly no number.

        Not `:.3f` unconditionally. A backend that cannot attribute a result to
        its source turn records None for the turn-keyed metrics, and formatting
        None with a float spec raises TypeError - so the first unattributed
        backend would have crashed the summary rather than printed it. A dash
        also reads correctly, which 0.000 would not.
        """
        if value is None:
            return f"{'-':>{width}}"
        return f"{value:>{width}.3f}"

    def line(label: str, stats: dict) -> str:
        return (
            f"  {label:<26}{stats['n']:>7,}"
            f"{cell(stats['recall@1'], 11)}{cell(stats['recall@10'], 11)}"
            f"{cell(stats['recall@30'], 11)}{cell(stats['full_recall@10'], 8)}"
            f"{cell(stats['hit@10'], 9)}{cell(stats['session@10'], 12)}"
            f"{cell(stats['MRR'], 8)}"
        )

    overall = means(out.rows)
    unattributed = (
        ["", ATTRIBUTION_UNAVAILABLE, ""] if not out.attributed else []
    )
    head = (
        f"  {'category':<26}{'n':>7}{'recall@1':>11}{'recall@10':>11}"
        f"{'recall@30':>11}{'FR@10':>8}{'hit@10':>9}{'session@10':>12}{'MRR':>8}"
    )
    scopes = f"{out.instances:,} scope" + ("" if out.instances == 1 else "s")
    lines = [
        "",
        f"{out.backend} on {out.dataset} via {out.path}",
        (f"{scopes}, {out.turns_written:,} turns written, "
         f"{out.scopes_resumed} already present, {out.seconds:.0f}s"),
        "",
        head,
        "  " + "-" * (len(head) - 2),
        line("overall", overall),
    ]
    by_category = {
        c: [r for r in out.rows if r["category"] == c]
        for c in sorted({r["category"] for r in out.rows if r["category"]})
    }
    for category, rows in by_category.items():
        lines.append(line(category, means(rows)))

    lines += unattributed
    lines += [
        "",
        "recall@k is the share of a question's cited turns returned in the top k;",
        "FR@k (full_recall@k) the share of questions with EVERY cited turn there,",
        "which is what a question citing several turns needs and recall@k overstates;",
        "session@k the share of its answer-bearing sessions represented there.",
        "",
        "This is retrieval, not QA accuracy. All three corpora publish model-judged",
        "accuracy and no model is called here, so these numbers are a CEILING on",
        "what any reader could answer from what came back, and are not comparable",
        "to a published LoCoMo or LongMemEval accuracy figure.",
    ]
    if overall.get("answer_scoreable"):
        lines += [
            "",
            (f"answer_words@10 is {overall['answer_words@10']:.3f}, over the "
             f"{overall['answer_scoreable']:,} of {overall['n']:,} questions"),
            "whose gold answer has two or more content words: the share of those words that",
            "appear in the top 10. A floor under what a reader could have written, not an",
            "accuracy score, and it undercounts every answer that paraphrases the transcript.",
            "The excluded questions supply no gold answer, or one that ten facts would match",
            'by chance ("yes", "2022").',
        ]
    return "\n".join(lines) + "\n"
