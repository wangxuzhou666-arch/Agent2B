"""Which answers a person adjudicates, and what the committed verdicts say about a run.

The rule scorer (``bench/score.py``) decides every answer automatically. The repo owner also
judges by hand every answer it does not mark correct, every pass that carries a risk flag a rule
can see, and a seeded random sample of the other passes (so their false-pass rate is estimated,
not assumed). ``bench.adjudicate`` exports those answers as a queue and imports the verdicts
into ``bench/adjudications/<run id>.jsonl``; ``bench.report`` shows the automatic and the
adjudicated numbers side by side. This module is the part both read: run ids, what each view
presented and its hash, the flags, the grouping and the sample, and the verdicts applied to a
result file.

* **One decision per group.** Answers a careful person would judge identically form one group:
  in a run, the same question, the same presented answer, the same evidence and the same
  automatic score. A and C (A's text after the lock) group together when the text is the same;
  B's two views of one answer (``B_seen``: narration, figures and table; ``B_text``: the
  narration) are one group, decided together or split. Repeats with identical answers collapse.
* **Batches.** B's router ask-backs (abstained, ``abstention_kind`` confirm, scope or
  which_report) are templated texts; the groups of one kind in a run are offered as one batch.
* **The sample** is drawn from the groups whose every answer is an unflagged pass and that hold
  no answer already queued; a seeded shuffle of those groups, then the first ``size``, so a
  larger sample contains the smaller one.
* **Verdict lines**: one per (view, question, repeat), keyed by run id, view, question, repeat
  and the hash of exactly what that view presented, so a verdict cannot attach to another
  answer: a line whose hash no longer matches the file is ignored (and counted).
"""

import json
import random
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .evidence import digest, record_key, resolve
from .score import ABSTAIN_RE, VIEWS, abstention_kind

QUEUE_SCHEMA = "bench-adjudication-queue/1"
VERDICTS_SCHEMA = "bench-verdicts/1"  # what the click-through page hands back
LINE_SCHEMA = "bench-verdict/1"  # one committed verdict line
ADJUDICATIONS = Path(__file__).resolve().parent / "adjudications"
SAMPLE_SIZE = 40  # unflagged pass groups drawn per run
SAMPLE_SEED = 2911

Key = tuple[str, str, int]  # view, question, repeat

FAMILIES = {"A": "AC", "C": "AC", "B_seen": "B", "B_text": "B"}
FAMILY_LABELS = {"AC": "A and C (the baseline's text, and the same text after the lock)",
                 "B": "B (twotrack: what the user sees, and the narration alone)"}

FLAGS = {
    "lock_changed": "the numeric lock removed numbers from this text (C) or this narration (B)",
    "words": "the answer writes a number in words",
    "zero": "the text states a zero or a negated count (no, none, zero, 没有, 零) on an "
            "answerable question",
    "hedge": "abstention or hedge language in an answer that also states a figure",
    "table_credit": "an expected figure or name was found only in the table, not in the text "
                    "or the figures",
    "derived": "a number is backed only by the scorer's derivations from the outputs, or by "
               "arithmetic the answer writes out, not stated by any output",
    "turn_limit": "the baseline ran out of turns: its last answer was forced without tools",
    "call_failed": "a model call of this answer failed and the system fell back (not a risk "
                   "flag for selection: the run is degraded)",
}
RISK_FLAGS = tuple(flag for flag in FLAGS if flag != "call_failed")
NEGATED_COUNT = re.compile(r"\b(?:no|none|zero)\b|没有|零", re.IGNORECASE)

# Why an answer is in the queue. A group is queued when one of its answers is a failure or a
# flagged pass; its unflagged passes come along as companions (judged by the same decision).
REASONS = {
    "failure": "the automatic scorer did not mark it correct",
    "flagged": "an automatic pass with a risk flag",
    "companion": "an unflagged pass judged together with a failure or flagged pass (the same "
                 "answer, or the other B view of it)",
    "sample": "an unflagged pass drawn at random to estimate the false-pass rate",
}
PASS = "pass"  # an unflagged pass that is not queued (the sample stands for these)
ASK_BACK_KINDS = ("confirm", "scope", "which_report")


def allowed_outcomes(answerable: bool) -> list[str]:
    """The outcomes an answer to such a question can have (the scorer's own)."""
    if answerable:
        return ["correct", "wrong_number", "abstained", "incomplete"]
    return ["correct", "wrong_number", "answered"]


def run_id(meta: Mapping[str, Any]) -> str:
    """``<started_at, compact>-<provider>-<model>``: the same for a file and its re-scores."""
    started = re.sub(r"[^0-9T]", "", str(meta["started_at"])[:19])
    return re.sub(r"[^A-Za-z0-9._-]+", "_", f"{started}-{meta['provider']}-{meta['model']}")


def presented(record: Mapping[str, Any], evidence: Mapping[str, Any] | None) -> dict[str, Any]:
    """Exactly what one view showed: the text, and for ``B_seen`` also the figure tiles
    (aggregates) and the table (rows shown, total row count)."""
    if record["view"] != "B_seen":
        return {"text": record["answer"]}
    result = (evidence or {}).get("result") or {}
    return {"text": record["answer"], "figures": result.get("aggregates") or {},
            "rows": result.get("rows") or [], "row_count": result.get("row_count")}


def answer_hash(record: Mapping[str, Any], evidence: Mapping[str, Any] | None) -> str:
    return digest(presented(record, evidence))


def flags_of(record: Mapping[str, Any], baseline: Mapping[str, Any] | None) -> list[str]:
    """The flags one answer carries. ``baseline`` is the A record of the same question run (C's
    turn limit is A's)."""
    score, view, detail = record["score"], record["view"], record.get("detail") or {}
    numbers = score["numbers"]
    found = []
    # C records what the lock stripped from A's text, B what it stripped from the narration
    stripped = detail.get("stripped") if view == "C" else detail.get("narrative_stripped")
    if (stripped or 0) > 0:
        found.append("lock_changed")
    if any(n.get("form") == "words" and n["role"] != "echo" for n in numbers):
        found.append("words")
    # stated: in the text; a zero figure tile is a computed figure next to it, not a statement
    if record["answerable"] and (
            any(n["value"] == 0 and n["role"] != "echo" and n["source"] == "text"
                for n in numbers)
            or NEGATED_COUNT.search(record["answer"] or "")):
        found.append("zero")
    if ABSTAIN_RE.search(record["answer"] or "") and any(n.get("claim", True) for n in numbers):
        found.append("hedge")
    if score.get("table_credit"):
        found.append("table_credit")
    if any(n["role"] == "supported" and n.get("basis") not in (None, "output") for n in numbers):
        found.append("derived")
    owner = record if view == "A" else baseline if view == "C" else None
    if owner is not None and (owner.get("detail") or {}).get("stop") == "max_turns":
        found.append("turn_limit")
    if record.get("model_errors"):
        found.append("call_failed")
    return found


# ---------------------------------------------------------------- copies and groups


@dataclass
class Copy:
    """One answer: a (view, question, repeat) of a run."""

    record: Mapping[str, Any]
    evidence: dict[str, Any] | None
    hash: str
    flags: list[str]
    reason: str = PASS

    @property
    def key(self) -> Key:
        return record_key(self.record)

    @property
    def outcome(self) -> str:
        return self.record["score"]["outcome"]


@dataclass
class Group:
    """Answers one decision covers."""

    id: str
    run_id: str
    family: str
    item_id: str
    copies: list[Copy] = field(default_factory=list)
    ask_back: str | None = None  # the router ask-back kind, when every answer is one

    @property
    def reasons(self) -> list[str]:
        return [r for r in REASONS if any(c.reason == r for c in self.copies)]

    @property
    def queued(self) -> bool:
        return any(c.reason in REASONS for c in self.copies)

    @property
    def primary(self) -> str:
        """The reason the group is counted under: failure, else flagged, else sample."""
        return next((r for r in ("failure", "flagged", "sample") if r in self.reasons), PASS)

    def views(self) -> list[str]:
        return [v for v in VIEWS if any(c.record["view"] == v for c in self.copies)]


@dataclass
class Selection:
    """Every answer of one run with its reason, grouped, with the sample drawn."""

    run_id: str
    copies: dict[Key, Copy]
    groups: list[Group]
    sample_seed: int
    sample_size: int

    def queued(self) -> list[Group]:
        return [g for g in self.groups if g.queued]


def _score_digest(record: Mapping[str, Any]) -> str:
    return digest(record["score"])


def _group_key(copy: Copy, by_key: Mapping[Key, Copy]) -> list[Any]:
    record = copy.record
    if FAMILIES[record["view"]] == "AC":
        return ["AC", record["item_id"], copy.hash, digest(copy.evidence),
                _score_digest(record)]
    seen = by_key.get(("B_seen", record["item_id"], record["repeat"]))
    text = by_key.get(("B_text", record["item_id"], record["repeat"]))
    return ["B", record["item_id"], *(
        [c.hash, digest(c.evidence), _score_digest(c.record)] if c else [None]
        for c in (seen, text))]


def select(results: Mapping[str, Any], *, sample_size: int = SAMPLE_SIZE,
           sample_seed: int = SAMPLE_SEED) -> Selection:
    """The answers of a run to adjudicate. Every record needs resolvable evidence."""
    records = results["records"]
    rid = run_id(results["meta"])
    raw = {record_key(r): r for r in records}
    copies: dict[Key, Copy] = {}
    for record in records:
        evidence = resolve(record, raw)
        baseline = raw.get(("A", record["item_id"], record["repeat"]))
        flags = flags_of(record, baseline)
        reason = ("failure" if record["score"]["outcome"] != "correct"
                  else "flagged" if any(f in RISK_FLAGS for f in flags) else PASS)
        copies[record_key(record)] = Copy(record, evidence, answer_hash(record, evidence),
                                          flags, reason)
    groups: dict[str, Group] = {}
    for copy in copies.values():
        key = _group_key(copy, copies)
        family, item_id = key[0], key[1]
        gid = f"{rid}/{item_id}/{family}/{digest(key)}"
        group = groups.setdefault(gid, Group(gid, rid, family, item_id))
        group.copies.append(copy)
    ordered = list(groups.values())
    for group in ordered:
        if group.queued:
            for copy in group.copies:
                if copy.reason == PASS:
                    copy.reason = "companion"
    pool = sorted(g.id for g in ordered if not g.queued)
    random.Random(f"{sample_seed}/{rid}").shuffle(pool)
    drawn = set(pool[:sample_size])
    for group in ordered:
        if group.id in drawn:
            for copy in group.copies:
                copy.reason = "sample"
        if group.family == "B":
            group.ask_back = _ask_back(group)
    return Selection(rid, copies, ordered, sample_seed, sample_size)


def _ask_back(group: Group) -> str | None:
    """The kind of router ask-back every answer of a B group is, if they all are one."""
    if not all(c.outcome == "abstained" for c in group.copies):
        return None
    kinds = {abstention_kind(c.record) for c in group.copies if c.record["view"] == "B_seen"}
    return kinds.pop() if len(kinds) == 1 and kinds <= set(ASK_BACK_KINDS) else None


# ---------------------------------------------------------------- committed verdicts


def verdict_path(directory: Path, rid: str) -> Path:
    return directory / f"{rid}.jsonl"


def read_lines(path: Path) -> list[dict[str, Any]] | None:
    """The verdict lines of a file, or None when there is no file."""
    if not path.exists():
        return None
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def line_key(line: Mapping[str, Any]) -> Key:
    return line["view"], line["item_id"], int(line["repeat"])


def write_lines(path: Path, lines: Iterable[Mapping[str, Any]]) -> None:
    order = {view: i for i, view in enumerate(VIEWS)}
    rows = sorted(lines, key=lambda line: (order[line["view"]], line["item_id"],
                                           int(line["repeat"])))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                            for row in rows), encoding="utf-8")


def with_outcome(record: Mapping[str, Any], outcome: str) -> dict[str, Any]:
    """The record as the adjudicated tables read it: the verdict's outcome, the rest as scored."""
    score = {**record["score"], "outcome": outcome, "correct": outcome == "correct",
             "wrong_number": outcome == "wrong_number"}
    return {**record, "score": score}


COVERAGE_REASONS = ("failure", "flagged", "sample", "companion")


@dataclass
class Adjudicated:
    """A result file with its verdicts applied."""

    run_id: str
    found: bool  # a verdict file exists for the run
    state: str  # none | partial | complete
    records: list[dict[str, Any]]  # every record; the verdict's outcome where one holds
    used: dict[Key, Mapping[str, Any]]
    stale: int  # lines whose answer hash no longer matches the file
    unknown: int  # lines for an answer the file does not hold, or another run
    invalid: int  # lines whose outcome no answer to that question can have
    duplicate: int  # lines for an answer an earlier line already decided
    coverage: dict[str, tuple[int, int]]  # reason -> (adjudicated, answers)
    other: int  # adjudicated answers outside the current selection
    left: int  # answers that keep their automatic outcome
    pool: Counter[str]  # per view, unflagged passes left out of the queue: what the sample
    # stands for
    movement: Counter[tuple[str, str, str]]  # (view, automatic, adjudicated) -> answers
    sample: list[dict[str, Any]]  # the sampled answers adjudicated, as adjudicated records

    @property
    def ignored(self) -> int:
        return self.stale + self.unknown + self.invalid + self.duplicate

    def queued(self) -> tuple[int, int]:
        """(answers of the queue adjudicated, answers in the queue)."""
        return (sum(got for got, _ in self.coverage.values()),
                sum(total for _, total in self.coverage.values()))


def adjudicated(results: Mapping[str, Any],
                lines: Sequence[Mapping[str, Any]] | None) -> Adjudicated:
    """``results`` with the verdict ``lines`` applied (None: no verdict file)."""
    rid = run_id(results["meta"])
    used: dict[Key, Mapping[str, Any]] = {}
    stale = unknown = invalid = duplicate = 0
    params: set[tuple[int, int]] = set()
    raw = {record_key(r): r for r in results["records"]}
    for line in lines or ():
        key = line_key(line)
        record = raw.get(key)
        if line.get("run_id") != rid or record is None:
            unknown += 1
            continue
        if line["answer_hash"] != answer_hash(record, resolve(record, raw)):
            stale += 1
            continue
        if line.get("outcome") not in allowed_outcomes(record["answerable"]):
            invalid += 1
            continue
        if key in used:
            duplicate += 1
        used[key] = line
        if "sample_seed" in line:
            params.add((int(line["sample_seed"]), int(line["sample_size"])))
    seed, size = max(params, key=lambda p: (p[1], p[0])) if params else (SAMPLE_SEED, SAMPLE_SIZE)
    selection = select(results, sample_size=size, sample_seed=seed)
    coverage = {reason: (sum(1 for c in selection.copies.values()
                             if c.reason == reason and c.key in used),
                         sum(1 for c in selection.copies.values() if c.reason == reason))
                for reason in COVERAGE_REASONS}
    done, queued = (sum(got for got, _ in coverage.values()),
                    sum(total for _, total in coverage.values()))
    state = "none" if not used else "complete" if done == queued else "partial"
    records = [with_outcome(r, used[record_key(r)]["outcome"]) if record_key(r) in used
               else dict(r) for r in results["records"]]
    movement: Counter[tuple[str, str, str]] = Counter(
        (key[0], raw[key]["score"]["outcome"], line["outcome"]) for key, line in used.items())
    sample = [with_outcome(raw[key], line["outcome"]) for key, line in used.items()
              if line.get("reason") == "sample"]
    other = sum(1 for key in used if selection.copies[key].reason == PASS)
    pool = Counter(c.record["view"] for c in selection.copies.values() if c.reason == PASS)
    return Adjudicated(rid, lines is not None, state, records, used, stale, unknown, invalid,
                       duplicate, coverage, other, len(raw) - len(used), pool, movement, sample)


def load(results: Mapping[str, Any], directory: Path = ADJUDICATIONS) -> Adjudicated:
    """``results`` with the verdicts committed for its run in ``directory`` applied."""
    return adjudicated(results, read_lines(verdict_path(directory, run_id(results["meta"]))))
