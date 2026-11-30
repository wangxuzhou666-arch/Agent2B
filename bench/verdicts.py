"""Which answers a person adjudicates, and what the committed verdicts say about a run.

The rule scorer (``bench/score.py``) decides every answer automatically. The repo owner judges
some of them by hand, by a policy over four strata: every answer the scorer did not mark correct
and every flagged pass of B are judged in full; the flagged passes of A and C and the unflagged
passes (of both families) are sampled, a seeded random sample per run, so their false-pass rate
is estimated, not assumed. ``bench.adjudicate`` exports those answers as a queue and imports the
verdicts into ``bench/adjudications/<run id>.jsonl``; ``bench.report`` shows the automatic and
the adjudicated numbers side by side. This module is the part both read: run ids, what each view
presented and its hash, the flags, the grouping, the strata and their samples, and the verdicts
applied to a result file.

* **One decision per group.** Answers a careful person would judge identically form one group:
  in a run, the same question, the same presented answer, the same evidence and the same
  automatic score. A and C (A's text after the lock) group together when the text is the same;
  B's two views of one answer (``B_seen``: narration, figures and table; ``B_text``: the
  narration) are one group, decided together or split. Repeats with identical answers collapse.
* **Strata.** Each group is in exactly one: ``failure`` (one of its answers is not marked
  correct), else ``flagged_b`` / ``flagged_ac`` (one of its passes carries a risk flag; by
  family), else ``unflagged``. The group is the sampling unit.
* **The policy** says, for the two strata that may be sampled, how many groups are drawn per run
  (or all of them), and the seed. A sample is a seeded shuffle of the stratum's groups, then the
  first ``size``: a larger sample contains the smaller one, and neither another stratum's size
  nor another run changes it.
* **Batches.** B's router ask-backs (abstained, ``abstention_kind`` confirm, scope or
  which_report, no figure stated) are templated texts; the groups of one kind, across every
  run of the queue, are offered as one batch. An ask-back states no figure, so a batch can
  only confirm them as abstained (``ASK_BACK_OUTCOMES``); another verdict is given item by item.
* **Verdict lines**: one per (view, question, repeat), keyed by run id, view, question, repeat
  and the hash of exactly what that view presented, so a verdict cannot attach to another
  answer: a line whose hash no longer matches the file is ignored (and counted). Each line also
  records the policy it was exported under and its own stratum, so the report can rebuild the
  selection and say when a run is complete.
"""

import json
import os
import random
import re
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .evidence import digest, record_key, resolve
from .score import ABSTAIN_RE, VIEWS, abstention_kind

QUEUE_SCHEMA = "bench-adjudication-queue/3"
VERDICTS_SCHEMA = "bench-verdicts/1"  # the verdict file an adjudicator writes for import
LINE_SCHEMA = "bench-verdict/2"  # one committed verdict line
ADJUDICATIONS = Path(__file__).resolve().parent / "adjudications"
SAMPLE_SIZE = 20  # groups drawn per run from each sampled stratum, by default
SAMPLE_SEED = 2911
ALL = "all"  # a stratum judged in full

Key = tuple[str, str, int]  # view, question, repeat

FAMILIES = {"A": "AC", "C": "AC", "B_seen": "B", "B_text": "B"}
FAMILY_LABELS = {"AC": "A and C (the baseline's text, and the same text after the lock)",
                 "B": "B (twotrack: what the user sees, and the narration alone)"}

FLAGS = {
    "lock_changed": "the numeric lock removed numbers from this text (C) or this narration (B)",
    "words": "the answer writes a number in words",
    "zero": "the text states a zero or a negated count (no, none, zero, 没有, 零) on an "
            "answerable question",
    "empty_zero": "on an unanswerable question, the answer shows a zero (in the text or a "
                  "figure tile) that the scorer did not count as a claim because every result "
                  "of the run was empty: the rule reads it as declining, which is right for "
                  "'no such order' and wrong for a confident '0 returned orders'",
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

# What one answer is. A group with a failure or a flagged pass judges its unflagged passes by
# the same decision: they are its companions.
REASONS = {
    "failure": "the automatic scorer did not mark it correct",
    "flagged": "an automatic pass with a risk flag",
    "companion": "an unflagged pass judged together with a failure or flagged pass (the same "
                 "answer, or the other B view of it)",
    "unflagged": "an unflagged pass in a group of unflagged passes",
}
ASK_BACK_KINDS = ("confirm", "scope", "which_report")
# What a batch of ask-backs can be judged: an answer that states no figure cannot show every
# expected figure (correct), a number nothing backs (wrong_number) or some figures (incomplete).
ASK_BACK_OUTCOMES = ("abstained",)

# The strata, in the order a group is put in the first that applies.
STRATA = {
    "failure": "groups with an answer the automatic scorer did not mark correct",
    "flagged_b": "B groups of passes, one of them with a risk flag",
    "flagged_ac": "A and C groups of passes, one of them with a risk flag",
    "unflagged": "groups whose every answer is an unflagged pass (both families)",
}
STRATUM_LABELS = {"failure": "Answers the scorer did not mark correct",
                  "flagged_b": "B's flagged passes", "flagged_ac": "A and C's flagged passes",
                  "unflagged": "Unflagged passes (both families)"}
SAMPLED = ("flagged_ac", "unflagged")  # a policy may sample these; the others are judged in full


@dataclass(frozen=True)
class Policy:
    """How much of each stratum is judged: per stratum that may be sampled, the groups drawn
    per run (None: all of them), and the seed of the samples. Failures and B's flagged passes
    are judged in full under every policy."""

    flagged_ac: int | None = SAMPLE_SIZE
    unflagged: int | None = SAMPLE_SIZE
    seed: int = SAMPLE_SEED

    def size(self, stratum: str) -> int | None:
        return getattr(self, stratum) if stratum in SAMPLED else None

    @property
    def name(self) -> str:
        sizes = (self.flagged_ac, self.unflagged)
        return ("default" if sizes == (SAMPLE_SIZE, SAMPLE_SIZE)
                else "all" if sizes == (None, None) else "custom")

    def as_json(self) -> dict[str, Any]:
        return {"name": self.name, "seed": self.seed,
                "strata": {s: ALL if self.size(s) is None else self.size(s) for s in STRATA}}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Policy":
        strata = data["strata"]
        return cls(**{s: None if strata[s] == ALL else int(strata[s]) for s in SAMPLED},
                   seed=int(data["seed"]))

    def selection(self, stratum: str) -> str:
        """``all`` or ``sample of N``."""
        size = self.size(stratum)
        return ALL if size is None else f"sample of {size}"


DEFAULT_POLICY = Policy()
EVERYTHING = Policy(flagged_ac=None, unflagged=None)  # every answer of the run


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
    # on an unanswerable question a zero of an all-empty result lets the answer pass as
    # declining; the rule cannot tell "no such order" from a confident "0 returns"
    if not record["answerable"] and any(n["role"] != "echo" and not n.get("claim", True)
                                        for n in numbers):
        found.append("empty_zero")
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
    reason: str = "unflagged"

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
    stratum: str = "unflagged"
    drawn: bool = False  # the policy calls for it: a stratum judged in full, or in the sample

    @property
    def reasons(self) -> list[str]:
        return [r for r in REASONS if any(c.reason == r for c in self.copies)]

    def views(self) -> list[str]:
        return [v for v in VIEWS if any(c.record["view"] == v for c in self.copies)]


@dataclass
class Selection:
    """Every answer of one run with its reason, grouped, each group in its stratum, the
    policy's samples drawn."""

    run_id: str
    copies: dict[Key, Copy]
    groups: list[Group]
    policy: Policy
    strata: dict[str, dict[str, Any]]  # stratum -> its selection and sizes in this run

    def queued(self) -> list[Group]:
        return [g for g in self.groups if g.drawn]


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


def stratum_of(group: Group) -> str:
    reasons = {c.reason for c in group.copies}
    if "failure" in reasons:
        return "failure"
    if "flagged" in reasons:
        return "flagged_b" if group.family == "B" else "flagged_ac"
    return "unflagged"


def draw(ids: Iterable[str], size: int | None, seed: int, rid: str, stratum: str) -> set[str]:
    """The groups of one stratum the policy calls for: all of them, or the first ``size`` of a
    seeded shuffle of their sorted ids (so a larger size contains the smaller)."""
    pool = sorted(ids)
    if size is None:
        return set(pool)
    random.Random(f"{seed}/{rid}/{stratum}").shuffle(pool)
    return set(pool[:size])


def select(results: Mapping[str, Any], policy: Policy = DEFAULT_POLICY) -> Selection:
    """The answers of a run to adjudicate under ``policy``. Every record needs resolvable
    evidence."""
    records = results["records"]
    rid = run_id(results["meta"])
    raw = {record_key(r): r for r in records}
    copies: dict[Key, Copy] = {}
    for record in records:
        evidence = resolve(record, raw)
        baseline = raw.get(("A", record["item_id"], record["repeat"]))
        flags = flags_of(record, baseline)
        reason = ("failure" if record["score"]["outcome"] != "correct"
                  else "flagged" if any(f in RISK_FLAGS for f in flags) else "unflagged")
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
        group.stratum = stratum_of(group)
        if group.stratum != "unflagged":
            for copy in group.copies:
                if copy.reason == "unflagged":
                    copy.reason = "companion"
        if group.family == "B":
            group.ask_back = _ask_back(group)
    strata = {}
    for stratum in STRATA:
        members = [g for g in ordered if g.stratum == stratum]
        drawn = draw((g.id for g in members), policy.size(stratum), policy.seed, rid, stratum)
        for group in members:
            group.drawn = group.id in drawn
        strata[stratum] = {
            "selection": "sample" if policy.size(stratum) is not None else ALL,
            "sample_size": policy.size(stratum),
            "groups": len(members), "answers": sum(len(g.copies) for g in members),
            "drawn": sum(1 for g in members if g.drawn),
            "drawn_answers": sum(len(g.copies) for g in members if g.drawn)}
    return Selection(rid, copies, ordered, policy, strata)


def _ask_back(group: Group) -> str | None:
    """The kind of router ask-back every answer of a B group is, if they all are one and none
    states a figure or has table credit (such an answer is decided on its own)."""
    if not all(c.outcome == "abstained" and not c.record["score"].get("table_credit")
               and not any(n.get("claim", True) for n in c.record["score"]["numbers"])
               for c in group.copies):
        return None
    kinds = {abstention_kind(c.record) for c in group.copies if c.record["view"] == "B_seen"}
    return kinds.pop() if len(kinds) == 1 and kinds <= set(ASK_BACK_KINDS) else None


# ---------------------------------------------------------------- committed verdicts


def verdict_path(directory: Path, rid: str) -> Path:
    return directory / f"{rid}.jsonl"


LINE_TEXT = ("run_id", "view", "item_id", "answer_hash", "outcome")  # text fields a line needs


def line_problem(line: Any) -> str | None:
    """Why a verdict line cannot be read (a hand edit, a truncated write), or None."""
    if not isinstance(line, dict):
        return "not a JSON object"
    missing = [k for k in (*LINE_TEXT, "repeat") if k not in line]
    if missing:
        return f"missing {', '.join(missing)}"
    if any(not isinstance(line[k], str) for k in LINE_TEXT):
        return "run_id, view, item_id, answer_hash and outcome must be text"
    if line["view"] not in VIEWS:
        return f"unknown view {line['view']!r}"
    if isinstance(line["repeat"], bool) or not isinstance(line["repeat"], int):
        return f"repeat {line['repeat']!r} is not a whole number"
    if line.get("policy") is not None:
        try:
            policy = Policy.from_json(line["policy"])
        except (KeyError, TypeError, ValueError, AttributeError):
            return "malformed policy"
        if any((policy.size(s) or 0) < 0 for s in SAMPLED):
            return "malformed policy (a negative sample size)"
    return None


@dataclass
class VerdictFile:
    """A verdict file as read: the lines that can be read, and where and why the others
    cannot (``<file> line <n>: <why>``)."""

    lines: list[dict[str, Any]]
    malformed: list[str]


def read_file(path: Path) -> VerdictFile | None:
    """A verdict file, or None when there is none. A line that is not JSON or not a verdict
    line is reported in ``malformed``, never raised."""
    if not path.exists():
        return None
    lines, malformed = [], []
    for n, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not text.strip():
            continue
        try:
            line = json.loads(text)
        except ValueError:
            malformed.append(f"{path.name} line {n}: not JSON")
            continue
        problem = line_problem(line)
        if problem:
            malformed.append(f"{path.name} line {n}: {problem}")
        else:
            lines.append(line)
    return VerdictFile(lines, malformed)


def read_lines(path: Path) -> list[dict[str, Any]] | None:
    """The readable verdict lines of a file, or None when there is no file (``read_file``
    also says which lines it left out)."""
    found = read_file(path)
    return None if found is None else found.lines


def line_key(line: Mapping[str, Any]) -> Key:
    return line["view"], line["item_id"], int(line["repeat"])


def _file_text(lines: Iterable[Mapping[str, Any]]) -> str:
    order = {view: i for i, view in enumerate(VIEWS)}
    rows = sorted(lines, key=lambda line: (order[line["view"]], line["item_id"],
                                           int(line["repeat"])))
    return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)


def _stage(path: Path, text: str) -> Path:
    """``text`` written to a new file beside ``path``, flushed to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def write_files(files: Mapping[Path, Iterable[Mapping[str, Any]]]) -> None:
    """Write verdict files, all of them or none. Each is staged beside its target, and only
    once every one is staged are they renamed into place (a rename replaces a file whole, so
    no reader sees a half-written one). If a rename fails, the files already replaced get
    their old contents back. A process killed between two renames leaves each file whole,
    old or new; importing the same decisions again then completes the rest."""
    staged: dict[Path, Path] = {}
    try:
        for path, lines in files.items():
            staged[path] = _stage(path, _file_text(lines))
        before = {path: path.read_text(encoding="utf-8") if path.exists() else None
                  for path in staged}
        replaced: list[Path] = []
        try:
            for path, temp in staged.items():
                os.replace(temp, path)
                replaced.append(path)
        except BaseException:
            for path in replaced:
                old = before[path]
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    os.replace(_stage(path, old), path)
            raise
    finally:
        for temp in staged.values():
            temp.unlink(missing_ok=True)


def write_lines(path: Path, lines: Iterable[Mapping[str, Any]]) -> None:
    write_files({path: lines})


def with_outcome(record: Mapping[str, Any], outcome: str) -> dict[str, Any]:
    """The record as the adjudicated tables read it: the verdict's outcome, the rest as scored."""
    score = {**record["score"], "outcome": outcome, "correct": outcome == "correct",
             "wrong_number": outcome == "wrong_number"}
    return {**record, "score": score}


def policy_of(lines: Iterable[Mapping[str, Any]]) -> Policy:
    """The policy a run's verdicts are complete against: the seed most lines were exported
    under, and per sampled stratum the largest sample of that seed (all beats any size). A line
    without a policy is left out; when no line has one, the default."""
    found = [Policy.from_json(line["policy"]) for line in lines if line.get("policy")]
    if not found:
        return DEFAULT_POLICY
    seeds = Counter(p.seed for p in found)
    seed = max(seeds, key=lambda s: (seeds[s], s))

    def widest(stratum: str) -> int | None:
        sizes = [p.size(stratum) for p in found if p.seed == seed]
        return None if None in sizes else max(s for s in sizes if s is not None)

    return Policy(flagged_ac=widest("flagged_ac"), unflagged=widest("unflagged"), seed=seed)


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
    policy: Policy  # what complete is measured against
    strata: dict[str, dict[str, Any]]  # the selection's strata under that policy
    coverage: dict[str, tuple[int, int]]  # stratum -> (answers judged, answers called for)
    other: int  # adjudicated answers outside the groups the policy calls for
    left: int  # answers that keep their automatic outcome
    unjudged: Counter[tuple[str, str]]  # (stratum, view) -> automatic passes without a
    # verdict: they keep their automatic outcome
    passes: Counter[tuple[str, str]]  # (stratum, view) -> automatic passes in the stratum
    judged_passes: dict[str, list[dict[str, Any]]]  # stratum -> automatic passes of groups
    # the policy calls for that hold a verdict, as adjudicated records
    movement: Counter[tuple[str, str, str]]  # (view, automatic, adjudicated) -> answers
    unjudged_failures: Counter[str]  # view -> answers the scorer did not mark correct that
    # hold no verdict: they keep their automatic outcome too
    malformed: list[str]  # lines that cannot be read at all: where, and why

    @property
    def ignored(self) -> int:
        return self.stale + self.unknown + self.invalid + self.duplicate + len(self.malformed)

    def queued(self) -> tuple[int, int]:
        """(answers of the queue adjudicated, answers in the queue)."""
        return (sum(got for got, _ in self.coverage.values()),
                sum(total for _, total in self.coverage.values()))

    def sampled(self) -> list[str]:
        """The strata the policy samples rather than judges in full."""
        return [s for s in STRATA if self.strata[s]["selection"] != ALL]

    def pending_in_full(self) -> int:
        """Answers of the strata the policy judges in full that hold no verdict yet. While
        there are any, a failure may be among the answers that keep their automatic outcome,
        and judging it can move a rate either way; once there are none, every answer left
        unjudged is a pass, which a verdict can only turn into a failure."""
        return sum(total - got for stratum, (got, total) in self.coverage.items()
                   if stratum not in self.sampled())

    def unjudged_of(self, view: str) -> int:
        """The passes of one view nobody judged, over every stratum."""
        return sum(n for (_, v), n in self.unjudged.items() if v == view)


def adjudicated(results: Mapping[str, Any], lines: Sequence[Mapping[str, Any]] | None,
                malformed: Sequence[str] = ()) -> Adjudicated:
    """``results`` with the verdict ``lines`` applied (None: no verdict file). ``malformed``
    names the lines of the file that could not be read (``read_file``); a line given here that
    is not a verdict line is counted with them."""
    rid = run_id(results["meta"])
    used: dict[Key, Mapping[str, Any]] = {}
    stale = unknown = invalid = duplicate = 0
    unread = list(malformed)
    raw = {record_key(r): r for r in results["records"]}
    for n, line in enumerate(lines or (), 1):
        problem = line_problem(line)
        if problem:
            unread.append(f"line {n} given: {problem}")
            continue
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
    policy = policy_of(used.values())
    selection = select(results, policy)
    called = {c.key: g.stratum for g in selection.queued() for c in g.copies}
    coverage = {s: (sum(1 for key, got in called.items() if got == s and key in used),
                    sum(1 for got in called.values() if got == s)) for s in STRATA}
    done, queued = (sum(got for got, _ in coverage.values()),
                    sum(total for _, total in coverage.values()))
    state = "none" if not used else "complete" if done == queued else "partial"
    records = [with_outcome(r, used[record_key(r)]["outcome"]) if record_key(r) in used
               else dict(r) for r in results["records"]]
    movement: Counter[tuple[str, str, str]] = Counter(
        (key[0], raw[key]["score"]["outcome"], line["outcome"]) for key, line in used.items())
    stratum_of_key = {c.key: g.stratum for g in selection.groups for c in g.copies}
    passes: Counter[tuple[str, str]] = Counter(
        (stratum_of_key[key], key[0]) for key, r in raw.items() if r["score"]["correct"])
    judged_passes: dict[str, list[dict[str, Any]]] = {s: [] for s in STRATA}
    for key, stratum in called.items():
        if key in used and raw[key]["score"]["correct"]:
            judged_passes[stratum].append(with_outcome(raw[key], used[key]["outcome"]))
    unjudged: Counter[tuple[str, str]] = Counter(
        (stratum_of_key[key], key[0]) for key, r in raw.items()
        if r["score"]["correct"] and key not in used)
    unjudged_failures: Counter[str] = Counter(
        key[0] for key, r in raw.items() if not r["score"]["correct"] and key not in used)
    other = sum(1 for key in used if key not in called)
    return Adjudicated(rid, lines is not None, state, records, used, stale, unknown, invalid,
                       duplicate, policy, selection.strata, coverage, other,
                       len(raw) - len(used), unjudged, passes, judged_passes, movement,
                       unjudged_failures, unread)


def load(results: Mapping[str, Any], directory: Path = ADJUDICATIONS) -> Adjudicated:
    """``results`` with the verdicts committed for its run in ``directory`` applied."""
    found = read_file(verdict_path(directory, run_id(results["meta"])))
    return (adjudicated(results, None) if found is None
            else adjudicated(results, found.lines, found.malformed))
