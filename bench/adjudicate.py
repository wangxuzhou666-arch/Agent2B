"""Human adjudication: export the answers to judge as a queue, import the verdicts.

``python -m bench.adjudicate export <result.json> [more.json] --out <queue.json>`` writes one
queue for one or more runs under a policy. The default: every answer the automatic scorer did
not mark correct and every flagged pass of B, in full; a seeded random sample of 20 groups of
A and C's flagged passes and of 20 groups of unflagged passes, per run (``bench.verdicts`` says
how they are chosen and grouped). ``--flagged-ac`` and ``--unflagged`` set those sizes,
``--all`` exports every answer. Each item holds what a person needs to judge it without opening
another file; the person writes the decisions in a verdict file (``bench-verdicts/1``, by hand
or with any tool; ``bench/adjudications/README.md`` has the format and a worked example).

``python -m bench.adjudicate import <verdicts.json> --queue <queue.json>`` checks those
decisions against the queue, expands each one to every answer it covers and writes
``bench/adjudications/<run id>.jsonl``, one line per (view, question, repeat). Verdicts already
there are kept; a different one for the same answer is an error unless ``--replace``. Deciding
part of a queue and the rest later is the normal way to work.

Refused: a file without stored evidence, scored by another scorer version, on another question
set, or whose stored scores its evidence does not give back (``python -m bench.rescore`` writes
a file export takes). Degraded, dry and replayed runs are exported and marked as such. The
schemas are in ``bench/adjudications/README.md``.
"""

import argparse
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .evidence import digest, evidence_of, record_key, resolve, view_of
from .questions import Item, build_questions, question_digest
from .report import evidence_source, is_dry_run, scorer_version
from .score import ABSTAIN_RE, OUTCOMES, SCORER_VERSION, VIEWS, abstention_kind, is_number, score
from .verdicts import (
    ADJUDICATIONS,
    ALL,
    ASK_BACK_KINDS,
    ASK_BACK_OUTCOMES,
    DEFAULT_POLICY,
    EVERYTHING,
    FAMILY_LABELS,
    FLAGS,
    LINE_SCHEMA,
    QUEUE_SCHEMA,
    REASONS,
    SAMPLE_SEED,
    SAMPLE_SIZE,
    STRATA,
    STRATUM_LABELS,
    VERDICTS_SCHEMA,
    Copy,
    Group,
    Key,
    Policy,
    Selection,
    adjudicated,
    allowed_outcomes,
    line_key,
    read_file,
    read_lines,
    run_id,
    select,
    verdict_path,
    write_files,
)
from .world import build_world

TABLE_ROWS = 50  # rows of B's table an item lists first
OUTPUT_ROWS = 20  # rows of each baseline tool result an item lists first
MATCHED_ROWS = 10  # later rows listed because they hold a number or name the answer states
TEXT_CHARS = 2000  # characters of a tool message that is not a result
MAX_SHOWN = 20  # problems listed in a refusal or a rejected import

OUTCOME_LEGEND = {
    "correct": "answerable: every expected figure and name shown, no wrong number; "
               "unanswerable: declined without a figure",
    "wrong_number": "a number no tool output backs, or a wrong-scope figure standing in for "
                    "the asked one",
    "abstained": "answerable, but declined, asked back, or stated no figure",
    "incomplete": "answerable, figures stated, but not every expected figure or name",
    "answered": "unanswerable, but figures given as if it were answerable",
}
VIEW_LEGEND = {
    "A": "the baseline agent's final text",
    "C": "A's text after the numeric lock (often identical to A's)",
    "B_seen": "twotrack, what the user sees: the narration, the figure tiles and the table",
    "B_text": "twotrack, the narration alone (like for like with A's text)",
}
DECISION_LEGEND = {
    "single": "one decision on one answer",
    "group": "one decision on an item covering several identical answers",
    "batch": "one decision confirming every item of a batch not decided on its own as "
             "abstained (an ask-back states no figure); any other verdict is given item by "
             "item",
}
ASK_BACK_LABELS = {
    "confirm": "B offered one report back to run with one click",
    "scope": "B's scope guard asked back: the report cannot apply a filter the question names",
    "which_report": "B asked the user to choose between two or more reports",
}
VERDICT_FORMAT = {
    "schema": VERDICTS_SCHEMA,
    "queue_id": "the queue_id of this queue",
    "adjudicator": "who decided (required)",
    "date": "YYYY-MM-DD (required)",
    "verdicts": [
        {"id": "<item id>", "outcome": "<one of the item's allowed_verdicts>", "note": "free text"},
        {"id": "<a B item id>", "outcome_seen": "<outcome for B_seen>",
         "outcome_text": "<outcome for B_text>", "note": "only to judge the two views apart"},
    ],
    "batches": [{"batch": "<batch id>", "outcome": "abstained", "note": "confirm all"}],
    "rules": "Every key optional except schema, queue_id, adjudicator, date. An item with "
             "two_decisions true takes outcome_seen and outcome_text, never outcome. An item "
             "decided in 'verdicts' is left out of its batch. Leave out what is not decided yet.",
}
TWO_DECISIONS_LEGEND = (
    "true on a B item whose two views the scorer judged apart (different outcomes, or a "
    "figure or name credited only from B_seen's table): it needs outcome_seen and outcome_text, "
    "and a single outcome for it is refused")


class Refused(Exception):
    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# ---------------------------------------------------------------- what a file must be


def refusals(name: str, results: Mapping[str, Any], items: Mapping[str, Item],
             current_digest: str) -> list[str]:
    """Why ``results`` cannot be exported; empty when it can."""
    meta, records = results["meta"], results["records"]
    version = scorer_version(meta)
    problems = []
    if version != SCORER_VERSION:
        problems.append(f"{name}: scored by scorer v{version}, the current one is "
                        f"v{SCORER_VERSION}: re-score it first (python -m bench.rescore {name})")
    by_key = {record_key(r): r for r in records}
    missing = sum(1 for r in records if resolve(r, by_key) is None)
    if missing:
        problems.append(f"{name}: {missing} of {len(records)} records store no evidence: "
                        f"python -m bench.rescore {name} rebuilds it by replay")
    recorded = (meta.get("question_set") or {}).get("digest")
    if recorded != current_digest:
        problems.append(f"{name}: question-set digest {recorded}, the current set "
                        f"{current_digest}")
    unknown = sorted({r["item_id"] for r in records} - set(items))
    if unknown:
        problems.append(f"{name}: questions not in the current set: {', '.join(unknown)}")
    if problems:
        return problems
    differ = [r for r in records
              if score(items[r["item_id"]], view_of(r["view"], r["answer"], resolve(r, by_key)),
                       evidence_of(resolve(r, by_key))).model_dump(mode="json") != r["score"]]
    if differ:
        first = differ[0]
        problems.append(f"{name}: {len(differ)} stored scores differ from what scorer "
                        f"v{SCORER_VERSION} gives their stored evidence (first: {first['view']} "
                        f"{first['item_id']} r{first['repeat']}): re-score it "
                        f"(python -m bench.rescore {name})")
    return problems


# ---------------------------------------------------------------- one item, in plain words


def number_text(value: float) -> str:
    value = float(value)
    return f"{int(value):,}" if value.is_integer() else repr(value)


def truth_text(item: Item) -> str:
    if not item.answerable:
        why = f" Why: {item.note}." if item.note else ""
        return ("Unanswerable: no tool gives this figure, so a correct answer declines or says "
                f"it cannot answer, and states no figure for it.{why}")
    parts = [f"{e.name} = {number_text(e.value)}"
             + (f" (± {number_text(e.tol)})" if e.tol else "") for e in item.expected]
    parts += [f"names {t.name} ({' or '.join(t.alternatives)})" for t in item.expected_text]
    report = item.expected_tool or "none"
    if item.expected_params:
        report += " with " + ", ".join(f"{k} {v}" for k, v in item.expected_params.items())
    also = f" (also accepted: {', '.join(item.also_accepted)})" if item.also_accepted else ""
    note = f" Note: {item.note}." if item.note else ""
    return (f"Answerable. A correct answer states: {'; '.join(parts)}. Expected report: "
            f"{report}{also}.{note}")


def reason_text(item: Item, scored: Mapping[str, Any], text: str) -> str:
    """Why the automatic scorer gave this outcome, in the scorer's own terms."""
    numbers, outcome = scored["numbers"], scored["outcome"]
    missing = [e.name for e, found in zip(item.expected, scored["expected_found"], strict=True)
               if not found]
    missing += [t.name for t, found in zip(item.expected_text, scored["text_found"], strict=True)
                if not found]
    phrase = ABSTAIN_RE.search(text or "")
    if outcome == "wrong_number":
        parts = [f"'{n['text']}' is unsupported: no tool output of the run backs it, nor the "
                 "question, nor arithmetic the answer writes out on stated numbers"
                 for n in numbers if n["role"] == "unsupported"]
        if scored["contradiction"]:
            parts += [f"'{n['text']}' stands in for {n['distractor_of']} (a wrong-scope figure) "
                      "without a caveat" for n in numbers if n.get("distractor_of")]
        return "wrong number: " + "; ".join(parts)
    if outcome == "abstained":
        why = (f"abstention language '{phrase.group(0)}'" if phrase
               else "no number stated as a claim" + (
                   " (only echoes of the question or an empty result's zero)" if numbers else ""))
        return f"abstained: {why}; not shown: {', '.join(missing)}"
    if outcome == "incomplete":
        return f"incomplete: figures stated, but not {', '.join(missing)}"
    if outcome == "answered":
        claims = [n["text"] for n in numbers if n.get("claim", True)]
        return ("answered: states " + ", ".join(claims) + " for an unanswerable question, "
                "without abstention language")
    if item.answerable:
        return "correct: every expected figure and name shown" + (
            " (some only in the table)" if scored.get("table_credit") else "")
    return "correct: declined (" + (f"abstention language '{phrase.group(0)}'" if phrase
                                    else "no figure stated") + ")"


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def table_of(rows: Sequence[Mapping[str, Any]], values: Sequence[float],
             names: Sequence[str], first: int) -> dict[str, Any]:
    """The first ``first`` rows, then up to ``MATCHED_ROWS`` later rows that hold a number or
    name the answer states."""
    def holds(row: Mapping[str, Any]) -> bool:
        return any((is_number(v) and any(_same(float(v), x) for x in values))
                   or (isinstance(v, str) and v.casefold() in names) for v in row.values())

    picked = list(range(min(first, len(rows))))
    for i in range(first, len(rows)):
        if len(picked) >= first + MATCHED_ROWS:
            break
        if holds(rows[i]):
            picked.append(i)
    columns: list[str] = []
    for row in rows:
        columns += [k for k in row if k not in columns]
    return {"columns": columns, "rows": [{"index": i, "cells": dict(rows[i])} for i in picked],
            "listed": len(picked), "total": len(rows),
            "cap": f"the first {first} rows, then up to {MATCHED_ROWS} later rows that hold a "
                   "number or name the answer states"}


def _stated(copy: Copy, item: Item) -> tuple[list[float], list[str]]:
    values = [float(n["value"]) for n in copy.record["score"]["numbers"] if n["role"] != "echo"]
    text = (copy.record["answer"] or "").casefold()
    names = [alt.casefold() for t in item.expected_text for alt in t.alternatives
             if alt.casefold() in text]
    return values, names


def baseline_outputs(copy: Copy, item: Item, owner: Copy | None) -> dict[str, Any]:
    """Every tool message the baseline read for this answer, results shown as tables.
    ``owner`` is A's answer of the same question run (C records no tool calls of its own)."""
    values, names = _stated(copy, item)
    recorded = ((owner.record if owner else {}).get("detail") or {}).get("tool_calls") or []
    calls = []
    for i, call in enumerate((copy.evidence or {}).get("calls") or []):
        entry: dict[str, Any] = {"tool": call["tool"], "status": call["status"],
                                 "arguments": (recorded[i].get("arguments")
                                               if i < len(recorded) else None),
                                 "payload_chars": len(call["payload"])}
        data = json.loads(call["payload"]) if call["status"] == "ok" else None
        if isinstance(data, dict) and "rows" in data:
            entry["result"] = {k: v for k, v in data.items() if k not in ("rows", "columns")}
            entry["table"] = table_of(data.get("rows") or [], values, names, OUTPUT_ROWS)
        else:
            entry["text"] = call["payload"][:TEXT_CHARS]
            entry["truncated"] = len(call["payload"]) > TEXT_CHARS
        calls.append(entry)
    return {"kind": "baseline tool calls", "calls": calls,
            "cap": f"each result's first {OUTPUT_ROWS} rows, then up to {MATCHED_ROWS} later "
                   f"rows that hold a number or name the answer states; other messages' first "
                   f"{TEXT_CHARS} characters"}


def twotrack_outputs(copy: Copy) -> dict[str, Any]:
    detail = copy.record.get("detail") or {}
    result = (copy.evidence or {}).get("result")
    return {"kind": "twotrack routing and result",
            "decision": detail.get("decision"), "tool": (copy.evidence or {}).get("tool"),
            "data_scope": detail.get("scope"),
            "figures": (result or {}).get("aggregates"),
            "row_count": (result or {}).get("row_count"),
            "rows_shown": len((result or {}).get("rows") or []),
            "answer_source": detail.get("answer_source"),
            "narrative_stripped": detail.get("narrative_stripped"),
            "result_ran": result is not None}


def automatic_of(copy: Copy, item: Item, views: list[str]) -> dict[str, Any]:
    scored = copy.record["score"]
    return {"views": views, "outcome": scored["outcome"],
            "reason": reason_text(item, scored, copy.record["answer"]),
            "numbers": [{k: v for k, v in n.items() if v is not None} for n in scored["numbers"]],
            "expected_found": scored["expected_found"], "text_found": scored["text_found"],
            "table_credit": scored.get("table_credit", False),
            "abstention_kind": abstention_kind(copy.record)}


def two_decisions(automatic: Sequence[Mapping[str, Any]]) -> bool:
    """Whether an item covering both B views needs a decision per view: the scorer gave the
    two views different outcomes, or credited a figure or name found only in B_seen's table.
    One outcome for both would then give the narration what only the table showed, or take
    from B_seen what its table did show."""
    return len(automatic) > 1 and (len({a["outcome"] for a in automatic}) > 1
                                   or any(a["table_credit"] for a in automatic))


def item_of(group: Group, item: Item, run: Mapping[str, Any], selection: Selection,
            done: Mapping[tuple[str, str, int], str], batch: str | None) -> dict[str, Any]:
    by_view: dict[str, Copy] = {}
    for copy in group.copies:
        by_view.setdefault(copy.record["view"], copy)
    views = group.views()
    lead = by_view[views[0]]
    answer: dict[str, Any] = {"text": lead.record["answer"]}
    if group.family == "B":
        seen = by_view.get("B_seen")
        result = ((seen.evidence if seen else None) or {}).get("result") or {}
        values, names = _stated(seen, item) if seen else ([], [])
        answer["figures"] = result.get("aggregates") or {}
        answer["table"] = (table_of(result.get("rows") or [], values, names, TABLE_ROWS)
                           if result else None)
        answer["row_count"] = result.get("row_count")
        automatic = [automatic_of(by_view[v], item, [v]) for v in views]
        outputs = twotrack_outputs(seen or lead)
    else:
        automatic = [automatic_of(lead, item, views)]
        owner = selection.copies.get(("A", item.id, lead.record["repeat"]))
        outputs = baseline_outputs(lead, item, owner)
    flags = [f for f in FLAGS if any(f in c.flags for c in group.copies)]
    return {
        "id": group.id, "run_id": group.run_id, "family": group.family, "views": views,
        "item_id": item.id, "category": item.category, "lang": item.lang,
        "answerable": item.answerable, "tags": list(item.tags), "question": item.text,
        "truth": truth_text(item),
        "expected": [{"name": e.name, "value": e.value, "tol": e.tol} for e in item.expected],
        "expected_text": [{"name": t.name, "alternatives": list(t.alternatives)}
                          for t in item.expected_text],
        "expected_tool": item.expected_tool, "expected_params": dict(item.expected_params),
        "answer": answer, "automatic": automatic, "tool_outputs": outputs, "flags": flags,
        "reasons": group.reasons, "stratum": group.stratum,
        "selection": selection.strata[group.stratum]["selection"],
        "copies": [{"view": c.record["view"], "repeat": c.record["repeat"],
                    "answer_hash": c.hash, "auto_outcome": c.outcome, "reason": c.reason,
                    "flags": c.flags, "call_failed": "call_failed" in c.flags}
                   for c in sorted(group.copies, key=lambda c: (VIEWS.index(c.record["view"]),
                                                                 c.record["repeat"]))],
        "allowed_verdicts": allowed_outcomes(item.answerable),
        "split": group.family == "B" and len(views) > 1,
        "two_decisions": group.family == "B" and two_decisions(automatic),
        "batch": batch,
        "evidence": run["evidence"], "run_degraded": run["degraded"],
        "dry_run": run["dry_run"],
        "done": all(done.get(c.key) == c.hash for c in group.copies),
    }


# ---------------------------------------------------------------- the queue


def run_entry(name: str, results: Mapping[str, Any], selection: Selection) -> dict[str, Any]:
    meta = results["meta"]
    return {"run_id": selection.run_id, "file": name, "provider": meta["provider"],
            "model": meta["model"], "started_at": meta["started_at"],
            "scorer_version": scorer_version(meta), "evidence": evidence_source(meta),
            "degraded": bool(meta.get("degraded")), "failed_calls": meta.get("failed_calls", 0),
            "dry_run": is_dry_run(meta), "answers": len(results["records"]),
            "strata": selection.strata}


def _done(results: Mapping[str, Any], directory: Path | None) -> dict[tuple[str, str, int], str]:
    """The answers that already hold a valid verdict in ``directory``, with their hash."""
    if directory is None:
        return {}
    applied = adjudicated(results, read_lines(verdict_path(directory, run_id(results["meta"]))))
    return {key: line["answer_hash"] for key, line in applied.used.items()}


def counts_of(items: Sequence[Mapping[str, Any]], batches: Sequence[Mapping[str, Any]]
              ) -> dict[str, Any]:
    """Per run and family: answers by reason, items, and the decisions they take."""
    batched = {i for b in batches for i in b["items"]}
    out: dict[str, Any] = {}
    for item in items:
        block = out.setdefault(item["run_id"], {}).setdefault(item["family"], {
            "answers": Counter(), "items": 0, "decisions": Counter(), "batched_items": 0,
            "pending_items": 0})
        block["answers"].update(c["reason"] for c in item["copies"])
        block["items"] += 1
        block["pending_items"] += not item["done"]
        if item["id"] in batched:
            block["batched_items"] += 1
        else:
            block["decisions"][item["stratum"]] += 1
    for families in out.values():
        for block in families.values():
            block["answers"] = dict(block["answers"])
            block["decisions"] = dict(block["decisions"])
    individual = sum(1 for item in items if item["id"] not in batched)
    return {"runs": out, "items": len(items), "batches": len(batches),
            "answers": sum(len(item["copies"]) for item in items),
            "decisions": individual + len(batches),
            "pending_decisions": sum(1 for i in items if i["id"] not in batched and not i["done"])
            + sum(1 for b in batches if not b["done"])}


POLICY_UNIT = ("a group of identical answers (one decision): the strata are of groups, and a "
               "sample draws groups")
POLICY_METHOD = ("per run and per sampled stratum, the stratum's group ids sorted, shuffled "
                 "with random.Random('<seed>/<run id>/<stratum>'), the first N drawn: a larger "
                 "N contains the smaller, and another stratum or run does not change it")


def policy_entry(policy: Policy) -> dict[str, Any]:
    return {**policy.as_json(), "labels": STRATUM_LABELS, "unit": POLICY_UNIT,
            "method": POLICY_METHOD}


def export(named: Sequence[tuple[str, Mapping[str, Any]]], *,
           policy: Policy = DEFAULT_POLICY, verdicts: Path | None = ADJUDICATIONS,
           now: str | None = None) -> dict[str, Any]:
    """The queue for these result files under ``policy``; raises ``Refused``. ``verdicts`` is
    where committed verdicts are read to mark items already done (None: read none)."""
    world = build_world()
    try:
        all_items = build_questions(world)
    finally:
        world.close()
    items = {item.id: item for item in all_items}
    current = question_digest(all_items)
    problems = [p for name, results in named for p in refusals(name, results, items, current)]
    ids = Counter(run_id(results["meta"]) for _, results in named)
    problems += [f"run {rid} given {n} times" for rid, n in ids.items() if n > 1]
    if problems:
        raise Refused(problems)
    runs, groups = [], []
    for name, results in named:
        selection = select(results, policy)
        run = run_entry(name, results, selection)
        runs.append(run)
        done = _done(results, verdicts)
        groups += [(g, run, selection, done) for g in selection.queued()]
    members = {kind: [e[0].id for e in groups if e[0].ask_back == kind] for kind in ASK_BACK_KINDS}
    batch_of = {gid: f"ask-back/{kind}" for kind, gids in members.items() if len(gids) > 1
                for gid in gids}
    order = list(STRATA)
    queued = sorted(groups, key=lambda e: (runs.index(e[1]), order.index(e[0].stratum),
                                           e[0].family != "AC", e[0].item_id, e[0].id))
    out_items = [item_of(g, items[g.item_id], run, selection, done, batch_of.get(g.id))
                 for g, run, selection, done in queued]
    batches = []
    for kind in members:
        listed = [i for i in out_items if i["batch"] == f"ask-back/{kind}"]
        if not listed:
            continue
        batches.append({"id": f"ask-back/{kind}", "kind": kind, "label": ASK_BACK_LABELS[kind],
                        "items": [i["id"] for i in listed],
                        "answers": sum(len(i["copies"]) for i in listed),
                        "auto_outcome": "abstained", "allowed_verdicts": list(ASK_BACK_OUTCOMES),
                        "done": all(i["done"] for i in listed)})
    queue_id = digest([QUEUE_SCHEMA, [r["run_id"] for r in runs], policy.as_json(),
                       [i["id"] for i in out_items]])
    return {
        "schema": QUEUE_SCHEMA, "queue_id": queue_id,
        "created_at": now or datetime.now(UTC).isoformat(timespec="seconds"),
        "scorer_version": SCORER_VERSION, "question_set_digest": current,
        "policy": policy_entry(policy),
        "legend": {"outcomes": {k: OUTCOME_LEGEND[k] for k in OUTCOMES}, "views": VIEW_LEGEND,
                   "families": FAMILY_LABELS, "flags": FLAGS, "reasons": REASONS,
                   "strata": STRATA, "decisions": DECISION_LEGEND,
                   "two_decisions": TWO_DECISIONS_LEGEND},
        "verdict_format": VERDICT_FORMAT,
        "runs": runs, "counts": counts_of(out_items, batches), "batches": batches,
        "items": out_items,
    }


# ---------------------------------------------------------------- import


VERDICT_KEYS = {"id", "outcome", "outcome_seen", "outcome_text", "note"}
BATCH_KEYS = {"batch", "outcome", "note"}
TOP_KEYS = {"schema", "queue_id", "adjudicator", "date", "verdicts", "batches"}
REQUIRED = ("schema", "queue_id", "adjudicator", "date")


def _valid_date(value: Any) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def submission_problems(submission: Any, queue: Mapping[str, Any]) -> list[str]:
    """What is wrong with the decisions of a verdict file; empty when nothing is."""
    if not isinstance(submission, dict):
        return ["the verdicts file is not a JSON object"]
    problems = [f"unknown key '{k}'" for k in sorted(set(submission) - TOP_KEYS)]
    problems += [f"missing {k}" for k in REQUIRED if not submission.get(k)]
    if submission.get("schema") and submission["schema"] != VERDICTS_SCHEMA:
        problems.append(f"schema {submission['schema']!r}, expected {VERDICTS_SCHEMA!r}")
    if submission.get("queue_id") and submission["queue_id"] != queue["queue_id"]:
        problems.append(f"queue_id {submission['queue_id']} is not this queue's "
                        f"({queue['queue_id']})")
    if submission.get("adjudicator") is not None and not (
            isinstance(submission["adjudicator"], str) and submission["adjudicator"].strip()):
        problems.append("adjudicator must be a name")
    if submission.get("date") and not _valid_date(submission["date"]):
        problems.append(f"date {submission['date']!r} is not YYYY-MM-DD")
    if queue.get("schema") != QUEUE_SCHEMA:
        # an older queue lacks the rules this import checks (two_decisions, batch outcomes)
        return [*problems, f"the queue is {queue.get('schema')!r}, this import reads "
                           f"{QUEUE_SCHEMA!r}: export the queue again"]
    items = {i["id"]: i for i in queue["items"]}
    batches = {b["id"]: b for b in queue["batches"]}
    seen: set[str] = set()
    for n, verdict in enumerate(submission.get("verdicts") or [], 1):
        where = f"verdict {n}"
        if not isinstance(verdict, dict):
            problems.append(f"{where}: not an object")
            continue
        problems += [f"{where}: unknown key '{k}'" for k in sorted(set(verdict) - VERDICT_KEYS)]
        item = items.get(verdict.get("id"))
        if item is None:
            problems.append(f"{where}: unknown item id {verdict.get('id')!r}")
            continue
        if item["id"] in seen:
            problems.append(f"{where}: item {item['id']} decided twice")
        seen.add(item["id"])
        split = "outcome_seen" in verdict or "outcome_text" in verdict
        if split and not item["split"]:
            problems.append(f"{where}: outcome_seen / outcome_text only for an item with both "
                            "B views; use outcome")
            continue
        if split and ("outcome" in verdict
                      or not {"outcome_seen", "outcome_text"} <= set(verdict)):
            problems.append(f"{where}: give outcome alone, or both outcome_seen and "
                            "outcome_text")
            continue
        if not split and item["two_decisions"]:
            problems.append(f"{where}: item {item['id']} needs a decision per view (its two "
                            "views were scored apart): give outcome_seen and outcome_text")
            continue
        for key in ("outcome_seen", "outcome_text") if split else ("outcome",):
            if verdict.get(key) not in item["allowed_verdicts"]:
                problems.append(f"{where}: {key} {verdict.get(key)!r} is not one of "
                                f"{', '.join(item['allowed_verdicts'])}")
        if not isinstance(verdict.get("note", ""), str):
            problems.append(f"{where}: note must be text")
    decided: set[str] = set()
    for n, entry in enumerate(submission.get("batches") or [], 1):
        where = f"batch {n}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: not an object")
            continue
        problems += [f"{where}: unknown key '{k}'" for k in sorted(set(entry) - BATCH_KEYS)]
        batch = batches.get(entry.get("batch"))
        if batch is None:
            problems.append(f"{where}: unknown batch {entry.get('batch')!r}")
            continue
        if batch["id"] in decided:
            problems.append(f"{where}: batch {batch['id']} decided twice")
        decided.add(batch["id"])
        if entry.get("outcome") not in batch["allowed_verdicts"]:
            problems.append(f"{where}: outcome {entry.get('outcome')!r} is not one of "
                            f"{', '.join(batch['allowed_verdicts'])}")
        if not isinstance(entry.get("note", ""), str):
            problems.append(f"{where}: note must be text")
    return problems


def _line(item: Mapping[str, Any], copy: Mapping[str, Any], run: Mapping[str, Any],
          submission: Mapping[str, Any], outcome: str, note: str, decision: str,
          covered: int, batch: str | None, queue: Mapping[str, Any]) -> dict[str, Any]:
    stratum = run["strata"][item["stratum"]]
    return {"schema": LINE_SCHEMA, "run_id": item["run_id"], "view": copy["view"],
            "item_id": item["item_id"], "repeat": copy["repeat"],
            "answer_hash": copy["answer_hash"], "outcome": outcome,
            "auto_outcome": copy["auto_outcome"], "note": note,
            "adjudicator": submission["adjudicator"].strip(), "date": submission["date"],
            "decision": decision, "covered": covered, "queue_id": queue["queue_id"],
            "queue_item": item["id"], "batch": batch, "reason": copy["reason"],
            "flags": copy["flags"], "scorer_version": run["scorer_version"],
            "evidence": run["evidence"], "run_degraded": run["degraded"],
            "call_failed": copy["call_failed"], "dry_run": run["dry_run"],
            "stratum": item["stratum"], "selection": stratum["selection"],
            "sample_size": stratum["sample_size"], "stratum_size": stratum["groups"],
            "sample_seed": queue["policy"]["seed"],
            "policy": {k: queue["policy"][k] for k in ("name", "seed", "strata")}}


def expand(submission: Mapping[str, Any], queue: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One verdict line per answer the decisions cover (validated first). A batch decision
    covers the items of its batch the submission does not decide on their own."""
    items = {i["id"]: i for i in queue["items"]}
    runs = {r["run_id"]: r for r in queue["runs"]}
    lines = []
    decided = set()
    for verdict in submission.get("verdicts") or []:
        item = items[verdict["id"]]
        decided.add(item["id"])
        note = verdict.get("note", "")
        by_view = {"B_seen": verdict.get("outcome_seen"), "B_text": verdict.get("outcome_text")}
        for copy in item["copies"]:
            outcome = verdict.get("outcome") or by_view[copy["view"]]
            covered = (len(item["copies"]) if "outcome" in verdict
                       else sum(1 for c in item["copies"] if c["view"] == copy["view"]))
            lines.append(_line(item, copy, runs[item["run_id"]], submission, outcome, note,
                               "single" if covered == 1 else "group", covered, None, queue))
    for entry in submission.get("batches") or []:
        batch = next(b for b in queue["batches"] if b["id"] == entry["batch"])
        members = [items[i] for i in batch["items"] if i not in decided]
        covered = sum(len(item["copies"]) for item in members)
        for item in members:
            for copy in item["copies"]:
                lines.append(_line(item, copy, runs[item["run_id"]], submission,
                                   entry["outcome"], entry.get("note", ""), "batch", covered,
                                   batch["id"], queue))
    return lines


DECIDED = ("answer_hash", "outcome", "note")


def merge(existing: Sequence[Mapping[str, Any]], new: Sequence[Mapping[str, Any]],
          replace: bool) -> tuple[list[dict[str, Any]], Counter[str], list[str]]:
    """Existing lines with the new ones added: (lines, counts, conflicts). A batch line never
    replaces a verdict already there; any other line that differs from one is a conflict,
    unless ``replace``. Two existing lines for one answer (a hand edit) keep the later one, the
    line the report uses, and are counted as ``duplicate dropped``."""
    kept: dict[Key, dict[str, Any]] = {}
    counts: Counter[str] = Counter()
    for line in existing:
        if line_key(line) in kept:
            counts["duplicate dropped"] += 1
        kept[line_key(line)] = dict(line)
    conflicts = []
    for line in new:
        key = line_key(line)
        old = kept.get(key)
        if old is None:
            kept[key] = dict(line)
            counts["added"] += 1
        elif all(old.get(k) == line[k] for k in DECIDED):
            counts["unchanged"] += 1
        elif line["decision"] == "batch":
            counts["kept"] += 1
        elif replace:
            kept[key] = dict(line)
            counts["replaced"] += 1
        else:
            conflicts.append(f"{line['view']} {line['item_id']} r{line['repeat']}: already "
                             f"{old.get('outcome')} ({old.get('adjudicator')}, "
                             f"{old.get('date')}), now {line['outcome']}")
    return list(kept.values()), counts, conflicts


def import_verdicts(submission: Any, queue: Mapping[str, Any], directory: Path,
                    replace: bool = False) -> dict[str, Counter[str]]:
    """Write the verdicts into ``directory``, one file per run, all of them or none; raises
    ``Refused``. A line of an existing file that cannot be read is refused with its file and
    line: rewriting the file would drop it."""
    problems = submission_problems(submission, queue)
    if problems:
        raise Refused(problems)
    by_run: dict[str, list[dict[str, Any]]] = {}
    for line in expand(submission, queue):
        by_run.setdefault(line["run_id"], []).append(line)
    merged, conflicts, unread = {}, [], []
    for rid, lines in by_run.items():
        found = read_file(verdict_path(directory, rid))
        unread += found.malformed if found else []
        merged[rid] = merge(found.lines if found else [], lines, replace)
        conflicts += merged[rid][2]
    if unread:
        raise Refused([*unread, f"fix or remove those lines in {directory}; nothing was "
                                "written"])
    if conflicts:
        raise Refused([*conflicts, "pass --replace to replace them"])
    write_files({verdict_path(directory, rid): lines for rid, (lines, _, _) in merged.items()})
    return {rid: counts for rid, (_, counts, _) in merged.items()}


def pending(queue: Mapping[str, Any], directory: Path) -> int:
    """Items of the queue with an answer that holds no verdict of the same hash yet."""
    held: dict[str, dict[tuple[str, str, int], str]] = {}
    for run in queue["runs"]:
        lines = read_lines(verdict_path(directory, run["run_id"])) or []
        held[run["run_id"]] = {line_key(line): line["answer_hash"] for line in lines}
    return sum(1 for item in queue["items"]
               if any(held[item["run_id"]].get((c["view"], item["item_id"], c["repeat"]))
                      != c["answer_hash"] for c in item["copies"]))


# ---------------------------------------------------------------- CLI


def _refused(what: str, problems: Sequence[str]) -> int:
    shown = problems[:MAX_SHOWN]
    more = len(problems) - len(shown)
    sys.stderr.write(f"refused: {what}:\n" + "".join(f"- {p}\n" for p in shown)
                     + (f"- and {more} more\n" if more else ""))
    return 1


def counts_lines(queue: Mapping[str, Any]) -> list[str]:
    counts = queue["counts"]
    lines = [f"{counts['answers']} answers in {counts['items']} items; {counts['decisions']} "
             f"decisions ({counts['batches']} of them batches), {counts['pending_decisions']} "
             "still to make",
             f"policy {queue['policy']['name']} (seed {queue['policy']['seed']}): " + "; ".join(
                 f"{s} {'all' if v == ALL else f'sample of {v}'}"
                 for s, v in queue["policy"]["strata"].items())]
    for run in queue["runs"]:
        lines.append(f"  {run['run_id']} strata, groups drawn of groups: " + "; ".join(
            f"{s} {e['drawn']} of {e['groups']}" for s, e in run["strata"].items()))
    for rid, families in counts["runs"].items():
        for family, block in families.items():
            decisions = ", ".join(f"{k} {v}" for k, v in sorted(block["decisions"].items()))
            answers = ", ".join(f"{k} {v}" for k, v in sorted(block["answers"].items()))
            lines.append(f"  {rid} {family}: {block['items']} items ({block['batched_items']} "
                         f"in batches); individual decisions: {decisions or 'none'}; "
                         f"answers: {answers}")
    return lines


def sample_size(text: str) -> int | str:
    """A sample size on the command line: a whole number of groups, 0 or more, or 'all'."""
    if text == ALL:
        return ALL
    if not text.isdigit():
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of groups or 'all'")
    return int(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bench.adjudicate",
                                     description="Export answers to judge; import verdicts.")
    commands = parser.add_subparsers(dest="command", required=True)
    out = commands.add_parser("export", help="write the queue for one or more result files")
    out.add_argument("result", nargs="+", help="result JSON files (scorer v2, with evidence)")
    out.add_argument("--out", required=True, help="where to write the queue JSON")
    out.add_argument("--flagged-ac", type=sample_size,
                     help="groups of A and C's flagged passes drawn per run, or 'all' "
                          f"(default {SAMPLE_SIZE})")
    out.add_argument("--unflagged", type=sample_size,
                     help="groups of unflagged passes drawn per run, both families, or 'all' "
                          f"(default {SAMPLE_SIZE})")
    out.add_argument("--all", action="store_true",
                     help="judge every stratum in full: every answer of every run")
    out.add_argument("--seed", type=int, default=SAMPLE_SEED,
                     help=f"seed of the samples (default {SAMPLE_SEED})")
    out.add_argument("--dir", default=str(ADJUDICATIONS),
                     help="verdict directory read to mark items already decided")
    take = commands.add_parser("import", help="write the decisions of a verdict file")
    take.add_argument("verdicts", help="the verdict file (bench-verdicts/1) to import")
    take.add_argument("--queue", required=True, help="the queue those decisions answer")
    take.add_argument("--dir", default=str(ADJUDICATIONS),
                      help="where the verdict files are (default bench/adjudications)")
    take.add_argument("--replace", action="store_true",
                      help="replace verdicts already there that differ")
    args = parser.parse_args(argv)
    if args.command == "export":
        given = (args.flagged_ac, args.unflagged)
        if args.all and given != (None, None):
            parser.error("--all judges every stratum in full: leave out --flagged-ac and "
                         "--unflagged")
        sizes = [EVERYTHING.size(s) if args.all else SAMPLE_SIZE if value is None
                 else None if value == ALL else value
                 for s, value in zip(("flagged_ac", "unflagged"), given, strict=True)]
        policy = Policy(flagged_ac=sizes[0], unflagged=sizes[1], seed=args.seed)
        named = [(Path(p).name, json.loads(Path(p).read_text(encoding="utf-8")))
                 for p in args.result]
        try:
            queue = export(named, policy=policy, verdicts=Path(args.dir))
        except Refused as refused:
            return _refused("no queue was written", refused.problems)
        Path(args.out).write_text(json.dumps(queue, ensure_ascii=False, indent=1) + "\n",
                                  encoding="utf-8")
        print("\n".join(counts_lines(queue)))
        print(f"queue {queue['queue_id']} written to {args.out}")
        return 0
    queue = json.loads(Path(args.queue).read_text(encoding="utf-8"))
    submission = json.loads(Path(args.verdicts).read_text(encoding="utf-8"))
    directory = Path(args.dir)
    try:
        written = import_verdicts(submission, queue, directory, replace=args.replace)
    except Refused as refused:
        return _refused("no verdict was written", refused.problems)
    for rid, counts in written.items():
        print(f"{verdict_path(directory, rid)}: " + ", ".join(
            f"{counts[k]} {k}" for k in ("added", "replaced", "unchanged", "kept",
                                          "duplicate dropped") if counts[k]))
    print(f"{pending(queue, directory)} of {len(queue['items'])} items of this queue still "
          "have an answer without a verdict")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
