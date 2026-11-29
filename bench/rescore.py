"""Score a result file again with the current scorer, without calling any model.

``python -m bench.rescore <result.json> [--out <path>]`` writes ``<stem>.rescored.json`` next to
the input (never over it): every record scored again from its evidence (``bench.evidence``),
the summary counted again from the records with the measured cost carried over,
``meta.scorer_version`` set to the current version, and ``meta.rescored`` saying when, from
which version, by which commit, and whether the evidence was ``stored`` in the file or
``replayed`` (an earlier re-score is kept under ``previous``).

* **Stored evidence.** Each record's evidence must match the digests its record holds (per
  baseline call ``payload_digest`` and ``payload_chars``, for twotrack ``result_digest``).
* **No stored evidence** (files scorer v1 wrote). The evidence is rebuilt by replaying, against
  freshly seeded data (one world per system and repeat, as the run had), the tool calls A
  recorded and the routing decisions B recorded. It is trusted only if it reproduces what the
  file does store: each call's status and payload length (and digest, if recorded); C's answer,
  stripped count and allowed-number count, which the numeric lock derives from A's payloads;
  B's aggregates, rows shown, data scope, and whether a result ran at all. Then the scores the
  file holds must come back under the rules of the version that wrote them: the whole score
  for the current version, and for v1 every part of the score that reads the evidence (each
  number's role and stand-in, the expected numbers and names found).
* **Refused**, saying what differed: another question set, other data, a failed check, a file
  that has evidence on some records only. A dry run is re-scored and stays labelled one.
"""

import argparse
import copy
import dataclasses
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from twotrack.core import RouteSource
from twotrack.core.guards.numeric_lock import is_backed
from twotrack.core.i18n import detect_language

from .baseline import BaselineRun, execute_call
from .config import RNG_SEED, SCALE, TODAY
from .evidence import digest, evidence_of, record_key, resolve, stored, view_of
from .questions import Item, build_questions, question_digest, question_numbers
from .report import is_dry_run, scorer_version, summary_of
from .run import git_info, write_results
from .score import (
    SCORER_VERSION,
    Evidence,
    View,
    _located_number,
    _text_found,
    is_number,
    matches,
    numbers_in,
    score,
    written,
)
from .systems import ablate, literal_numbers
from .world import World, build_world, data_digest, template_workflow_runner

MAX_SHOWN = 20  # problems listed in a refusal; the rest are counted
Key = tuple[str, str, int]
Lookup = Callable[[Mapping[str, Any]], dict[str, Any] | None]


class Refused(Exception):
    """The file was not re-scored; ``problems`` says what differed."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def label(record: Mapping[str, Any]) -> str:
    return f"{record['view']} {record['item_id']} r{record['repeat']}"


def default_out(source: Path) -> Path:
    return source.with_name(f"{source.stem}.rescored.json")


# ---------------------------------------------------------------- what the file was measured on


def question_problems(meta: Mapping[str, Any], records: Sequence[Mapping[str, Any]],
                      all_items: Sequence[Item]) -> list[str]:
    problems = []
    current = question_digest(all_items)
    recorded = (meta.get("question_set") or {}).get("digest")
    if recorded != current:
        problems.append(f"question-set digest differs: the file has {recorded}, the current "
                        f"set {current}")
    known = {item.id for item in all_items}
    unknown = sorted({r["item_id"] for r in records} - known)
    if unknown:
        problems.append(f"questions not in the current set: {', '.join(unknown)}")
    return problems


def data_problems(meta: Mapping[str, Any], current: str) -> list[str]:
    data = meta.get("data") or {}
    problems = [f"data {key} differs: the file has {data.get(key)!r}, the current data {value!r}"
                for key, value in (("rng_seed", RNG_SEED), ("scale", SCALE),
                                   ("today", TODAY.isoformat()))
                if data.get(key) != value]
    recorded = {d for runs in (data.get("digests") or {}).values() for run in runs
                for d in (run.get("before"), run.get("after"))}
    if not recorded:
        problems.append("the file records no data digest")
    elif recorded != {current}:
        problems.append(f"data digest differs: the file has {', '.join(sorted(map(str, recorded)))}"
                        f", the current seeded data {current}")
    return problems


# ---------------------------------------------------------------- evidence against its record


def _differs(where: str, what: str, got: Any, recorded: Any) -> str:
    return f"{where}: {what} {got}, the record says {recorded}"


def baseline_problems(record: Mapping[str, Any], evidence: Mapping[str, Any],
                      owner: Mapping[str, Any] | None, need_digest: bool) -> list[str]:
    """A's calls against the record's ``tool_calls``; C's lock against A's payloads. ``owner``
    is the A record of the same question run, for C (None when the run had no A)."""
    where = label(record)
    calls = evidence.get("calls") or []
    payloads = [call["payload"] for call in calls]
    problems = []
    if record["view"] == "A":
        recorded = record["detail"].get("tool_calls") or []
        if len(recorded) != len(calls):
            problems.append(_differs(where, "tool calls", len(calls), len(recorded)))
        for i, (call, tc) in enumerate(zip(calls, recorded, strict=False), 1):
            at = f"{where} call {i} ({tc.get('name')})"
            if call["tool"] != tc.get("name"):
                problems.append(_differs(at, "tool", call["tool"], tc.get("name")))
            if call["status"] != tc.get("status"):
                problems.append(_differs(at, "status", call["status"], tc.get("status")))
            if len(call["payload"]) != tc.get("payload_chars"):
                problems.append(_differs(at, "payload characters", len(call["payload"]),
                                         tc.get("payload_chars")))
            if "payload_digest" in tc:
                if digest(call["payload"]) != tc["payload_digest"]:
                    problems.append(_differs(at, "payload digest", digest(call["payload"]),
                                             tc["payload_digest"]))
            elif need_digest:
                problems.append(f"{at}: the record holds no payload digest")
    if record["view"] == "C":
        detail = record["detail"]
        allowed = len(set(literal_numbers(payloads)))
        if allowed != detail.get("allowed_numbers"):
            problems.append(_differs(where, "numbers the lock allows", allowed,
                                     detail.get("allowed_numbers")))
        if owner is not None:
            locked = ablate(BaselineRun(answer=owner["answer"], turns=0, stop="answer",
                                        payloads=payloads))
            if locked.stripped != detail.get("stripped"):
                problems.append(_differs(where, "numbers the lock strips", locked.stripped,
                                         detail.get("stripped")))
            if locked.answer != record["answer"]:
                problems.append(f"{where}: the lock over A's answer leaves a different answer "
                                "than C recorded")
    return problems


def twotrack_problems(record: Mapping[str, Any], evidence: Mapping[str, Any],
                      need_digest: bool) -> list[str]:
    """B's result against what the record shows of it."""
    where = label(record)
    detail = record["detail"]
    result = evidence.get("result")
    problems = []
    if (result is not None) != (detail.get("scope") is not None):
        problems.append(f"{where}: " + ("a result ran, the record shows none" if result is not None
                                        else "no result ran, the record shows one"))
    aggregates = (result or {}).get("aggregates") or {}
    if aggregates != (detail.get("aggregates") or {}):
        changed = sorted(k for k in {*aggregates, *(detail.get("aggregates") or {})}
                         if aggregates.get(k) != (detail.get("aggregates") or {}).get(k))
        problems.append(f"{where}: aggregates differ from the record ({', '.join(changed)})")
    rows = len((result or {}).get("rows") or [])
    if rows != (detail.get("rows_shown") or 0):
        problems.append(_differs(where, "rows", rows, detail.get("rows_shown")))
    if "result_digest" in detail:
        if digest(result) != detail["result_digest"]:
            problems.append(_differs(where, "result digest", digest(result),
                                     detail["result_digest"]))
    elif need_digest:
        problems.append(f"{where}: the record holds no result digest")
    return problems


def evidence_problems(records: Sequence[Mapping[str, Any]], by_key: Mapping[Key, Any],
                      lookup: Lookup, need_digest: bool) -> list[str]:
    problems = []
    for record in records:
        evidence = lookup(record)
        if evidence is None:
            continue
        if evidence["system"] == "baseline":
            owner = by_key.get(("A", record["item_id"], record["repeat"]))
            problems += baseline_problems(record, evidence, owner, need_digest)
        else:
            problems += twotrack_problems(record, evidence, need_digest)
    return problems


# ---------------------------------------------------------------- replay


def _baseline_replay(world: World, record: Mapping[str, Any]) -> dict[str, Any]:
    calls = []
    for tc in record["detail"].get("tool_calls") or []:
        arguments = tc.get("arguments")
        # a valid call records its arguments parsed, an invalid one the raw text
        raw = json.dumps(arguments) if isinstance(arguments, dict) else arguments
        call, payload, _ = execute_call(world, tc["name"], raw)
        calls.append({"tool": tc["name"], "status": call.status, "payload": payload})
    return stored({"system": "baseline", "calls": calls})


def _twotrack_replay(world: World, record: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    """B's evidence (as ``twotrack_evidence`` builds it) and the data scope of its result."""
    decision = record["detail"].get("decision") or {}
    result = None
    if decision.get("kind") in ("tool", "workflow"):
        # the request facts the engine gives a target (its audit request id aside): the reply
        # language picks the language of the data scope
        question = record["question"]
        ctx = dataclasses.replace(world.ctx(), facts={"query": question,
                                                      "language": detect_language(question)})
        outcome = world.pipeline.run(ctx, decision["target"],
                                     dict(decision.get("params") or {}),
                                     workflow_runner=template_workflow_runner,
                                     route_source=RouteSource.RULE)
        result = outcome.result
    if result is None:
        return stored({"system": "twotrack", "tool": decision.get("target"), "result": None}), None
    evidence = {"system": "twotrack", "tool": result.provenance.tool,
                "result": {"rows": list(result.rows), "aggregates": dict(result.aggregates),
                           "row_count": result.provenance.row_count}}
    return stored(evidence), result.provenance.scope


def replay(meta: Mapping[str, Any], records: list[dict[str, Any]],
           by_key: Mapping[Key, Any]) -> list[str]:
    """Rebuild the evidence of a file that stores none, check it, and write it into the records
    (with the digests a native run records), or return what differed. The replay reads through
    the world's read-only store, as the run did."""
    if not (meta.get("data") or {}).get("unchanged"):
        return ["the run changed its data, so the seeded data is not what it read"]
    problems = [f"{label(r)}: C ran without A, so the tool calls it read are not recorded"
                for r in records
                if r["view"] == "C" and ("A", r["item_id"], r["repeat"]) not in by_key]
    if problems:
        return problems
    worlds: dict[tuple[str, int], World] = {}

    def world_for(system: str, repeat: int) -> World:
        if (system, repeat) not in worlds:
            worlds[(system, repeat)] = build_world()
        return worlds[(system, repeat)]

    rebuilt: dict[Key, dict[str, Any]] = {}
    try:
        for record in records:  # in run order: each world answers its questions in turn
            if record["view"] == "A":
                rebuilt[record_key(record)] = _baseline_replay(
                    world_for("baseline", record["repeat"]), record)
            elif record["view"] == "B_seen":
                evidence, scope = _twotrack_replay(world_for("twotrack", record["repeat"]),
                                                   record)
                rebuilt[record_key(record)] = evidence
                if evidence["result"] is not None and scope != record["detail"].get("scope"):
                    problems.append(_differs(label(record), "data scope", repr(scope),
                                             repr(record["detail"].get("scope"))))
    finally:
        for world in worlds.values():
            world.close()

    def lookup(record: Mapping[str, Any]) -> dict[str, Any] | None:
        owner = {"A": "A", "C": "A", "B_seen": "B_seen", "B_text": "B_seen"}[record["view"]]
        return rebuilt.get((owner, record["item_id"], record["repeat"]))

    problems += evidence_problems(records, by_key, lookup, need_digest=False)
    if problems:
        return problems
    for record in records:
        key, evidence = record_key(record), lookup(record)
        if record["view"] in ("A", "B_seen"):
            record["evidence"] = rebuilt[key]
        else:
            record["evidence"] = {"shared_with": "A" if record["view"] == "C" else "B_seen"}
        if evidence["system"] == "baseline":
            for tc, call in zip(record["detail"].get("tool_calls") or [], evidence["calls"],
                                strict=False):
                tc["payload_digest"] = digest(call["payload"])
        else:
            record["detail"]["result_digest"] = digest(evidence["result"])
    return []


# ---------------------------------------------------------------- the scores the file holds


def v1_reading(item: Item, view: View, evidence: Evidence) -> dict[str, Any]:
    """The part of a scorer v1 score that reads the evidence: each number shown with its role
    and the expected figure it stands in for, and which expected numbers and names were found.
    Rebuilt with v1's rules (commit a5502f8) from the helpers they used, none of which has
    changed since: the pools and ``Evidence.backs``, ``matches``, ``numbers_in``, the locators.
    v1's abstention phrases did change, but they read the answer, not the evidence."""
    shown = [(n, "text") for n in numbers_in(view.text)]
    shown += [(written(v), "aggregate") for v in view.aggregates.values() if is_number(v)]
    echoes = [*question_numbers(item.text), *(n.value for n in numbers_in(item.text))]
    found = [False] * len(item.expected)
    numbers = []
    for number, source in shown:
        hits = [i for i, e in enumerate(item.expected) if matches(number, e)]
        if hits and evidence.coincidence(number, item.accepted_tools):
            hits = []
        for i in hits:
            found[i] = True
        if hits:
            role = "expected"
        elif is_backed(number, echoes):
            role = "echo"
        elif evidence.backs(number):
            role = "supported"
        else:
            role = "unsupported"
        stands_in = None
        if role in ("supported", "unsupported"):
            stands_in = next((e.name for e in item.expected
                              if e.distractors and is_backed(number, e.distractors)), None)
        numbers.append({"text": number.text, "source": source, "role": role,
                        "distractor_of": stands_in})
    for i, e in enumerate(item.expected):
        if not found[i] and _located_number(item, e, view):
            found[i] = True
    return {"numbers": numbers, "expected_found": found,
            "text_found": [_text_found(item, t, view) for t in item.expected_text]}


def _v1_recorded(stored_score: Mapping[str, Any]) -> dict[str, Any]:
    return {"numbers": [{k: n.get(k) for k in ("text", "source", "role", "distractor_of")}
                        for n in stored_score["numbers"]],
            "expected_found": stored_score["expected_found"],
            "text_found": stored_score["text_found"]}


def _number_change(got: list[dict[str, Any]], recorded: list[dict[str, Any]]) -> str:
    for new, old in zip(got, recorded, strict=False):
        if new != old:
            return (f"'{old['text']}' was {old['role']}, the evidence makes it {new['role']}"
                    if new["text"] == old["text"] else
                    f"reads '{new['text']}' where v1 read '{old['text']}'")
    return f"{len(got)} numbers, v1 read {len(recorded)}"


def score_problems(records: Sequence[Mapping[str, Any]], items: Mapping[str, Item],
                   lookup: Lookup, version: str, required: bool) -> list[str]:
    """The scores the file holds against the evidence, under the rules that wrote them."""
    if version not in (SCORER_VERSION, "1"):
        return [f"no rules of scorer v{version} to check the replay against"] if required else []
    problems = []
    for record in records:
        evidence = lookup(record)
        item = items[record["item_id"]]
        view = view_of(record["view"], record["answer"], evidence)
        if version == SCORER_VERSION:
            got = score(item, view, evidence_of(evidence)).model_dump(mode="json")
            if got != record["score"]:
                problems.append(f"{label(record)}: scorer v{version} scores this evidence "
                                f"{got['outcome']}, the record holds {record['score']['outcome']}"
                                " from the same version")
            continue
        got, recorded = v1_reading(item, view, evidence_of(evidence)), _v1_recorded(record["score"])
        if got["numbers"] != recorded["numbers"]:
            problems.append(f"{label(record)}: under scorer v1 "
                            f"{_number_change(got['numbers'], recorded['numbers'])}")
        for what in ("expected_found", "text_found"):
            if got[what] != recorded[what]:
                problems.append(f"{label(record)}: under scorer v1 {what} is {got[what]}, the "
                                f"record holds {recorded[what]}")
    return problems


# ---------------------------------------------------------------- the re-score


def rescore(results: Mapping[str, Any], *, now: str | None = None) -> dict[str, Any]:
    """``results`` scored again with the current scorer (a new dict); raises ``Refused``."""
    out = copy.deepcopy(dict(results))
    meta, records = out["meta"], out["records"]
    world = build_world()
    try:
        all_items, seeded = build_questions(world), data_digest(world)
    finally:
        world.close()
    problems = [*question_problems(meta, records, all_items), *data_problems(meta, seeded)]
    if problems:
        raise Refused(problems)
    items = {item.id: item for item in all_items}
    by_key = {record_key(r): r for r in records}
    holding = [r for r in records if r.get("evidence")]
    dangling = [r for r in holding if resolve(r, by_key) is None]
    if dangling:
        raise Refused([f"{label(r)}: its evidence points to "
                       f"{r['evidence'].get('shared_with')}, which the file does not hold"
                       for r in dangling])
    if holding and len(holding) < len(records):
        raise Refused([f"{len(records) - len(holding)} of {len(records)} records carry no "
                       "evidence: a file is re-scored from stored evidence or replayed whole"])
    mode = "stored" if holding else "replayed"
    problems = (evidence_problems(records, by_key, lambda r: resolve(r, by_key), True)
                if mode == "stored" else replay(meta, records, by_key))
    from_version = scorer_version(meta)
    if not problems:
        problems = score_problems(records, items, lambda r: resolve(r, by_key), from_version,
                                  required=mode == "replayed")
    if problems:
        raise Refused(problems)
    changed = 0
    for record in records:
        evidence = resolve(record, by_key)
        item = items[record["item_id"]]
        new = score(item, view_of(record["view"], record["answer"], evidence),
                    evidence_of(evidence)).model_dump(mode="json")
        changed += new["outcome"] != record["score"]["outcome"]
        record["score"] = new
    out["summary"] = summary_of(out)  # carries the cost over from the file's summary
    meta["scorer_version"] = SCORER_VERSION
    meta["rescored"] = {
        "at": now or datetime.now(UTC).isoformat(timespec="seconds"),
        "from_version": from_version,
        "git": git_info(),
        "evidence": mode,
        "dry_run": is_dry_run(meta),
        "outcomes_changed": changed,
        "previous": meta.get("rescored"),
    }
    return out


# ---------------------------------------------------------------- CLI


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m bench.rescore",
        description="Score a result file again with the current scorer, offline.")
    parser.add_argument("result", help="a result JSON file from bench.run or bench.rescore")
    parser.add_argument("--out", default=None,
                        help="where to write it (default <stem>.rescored.json next to it)")
    args = parser.parse_args(argv)
    source = Path(args.result)
    out = Path(args.out) if args.out else default_out(source)
    if out.resolve() == source.resolve():
        sys.stderr.write(f"refused: {out} is the input; a re-score never overwrites it\n")
        return 2
    results = json.loads(source.read_text(encoding="utf-8"))
    try:
        rescored = rescore(results)
    except Refused as refused:
        shown = refused.problems[:MAX_SHOWN]
        more = len(refused.problems) - len(shown)
        sys.stderr.write(f"refused: {source.name} was not re-scored:\n"
                         + "".join(f"- {p}\n" for p in shown)
                         + (f"- and {more} more\n" if more else ""))
        return 1
    write_results(rescored, out)
    done = rescored["meta"]["rescored"]
    print(f"re-scored {len(rescored['records'])} records from scorer v{done['from_version']} to "
          f"v{SCORER_VERSION} ({done['evidence']} evidence): {done['outcomes_changed']} "
          f"outcomes changed{'; a dry run, still labelled one' if done['dry_run'] else ''}")
    print(f"written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
