"""Human adjudication: which answers are queued and how they are grouped, the queue's contents,
the verdicts imported from it, and the report's adjudicated numbers. Every run here is a dry
run (two repeats, so identical answers collapse across them)."""

import copy
import json
import re
from collections import Counter

import pytest
from bench.adjudicate import (
    Refused,
    export,
    import_verdicts,
    main,
    submission_problems,
    table_of,
    two_decisions,
)
from bench.evidence import evidence_of, record_key, resolve, view_of
from bench.questions import Item
from bench.report import (
    ADJUDICATED_RATES,
    COMPARED_RATES,
    by_view,
    render,
    render_comparison,
)
from bench.run import RunConfig, run_benchmark
from bench.score import OUTCOMES, RATES, score
from bench.verdicts import (
    EVERYTHING,
    LINE_SCHEMA,
    REASONS,
    STRATA,
    VERDICTS_SCHEMA,
    Policy,
    adjudicated,
    allowed_outcomes,
    answer_hash,
    flags_of,
    load,
    read_lines,
    run_id,
    select,
    verdict_path,
    with_outcome,
)

NOW = "2026-11-29T00:00:00+00:00"


@pytest.fixture(scope="module")
def run():
    return json.loads(json.dumps(run_benchmark(RunConfig(repeats=2)), ensure_ascii=False))


@pytest.fixture(scope="module")
def queue(run):
    return export([("run.json", run)], verdicts=None, now=NOW)


def other_run(run, model="other-model"):
    """``run`` as if another model had given the same answers: another run id."""
    other = copy.deepcopy(run)
    other["meta"]["model"] = model
    return other


def rescored(results, by_id, key, **changes):
    """``results`` with one record changed and scored again, so the file stays consistent."""
    out = copy.deepcopy(results)
    by_key = {record_key(r): r for r in out["records"]}
    record = by_key[key]
    record.update(changes)
    evidence = resolve(record, by_key)
    record["score"] = score(by_id[record["item_id"]],
                            view_of(record["view"], record["answer"], evidence),
                            evidence_of(evidence)).model_dump(mode="json")
    return out


def items_with(queue, test):
    return [item for item in queue["items"] if test(item)]


def submission(queue, verdicts=(), batches=(), **top):
    return {"schema": VERDICTS_SCHEMA, "queue_id": queue["queue_id"], "adjudicator": "tester",
            "date": "2026-11-30", "verdicts": list(verdicts), "batches": list(batches), **top}


def decision(item, outcome=None):
    """A valid decision on ``item``: ``outcome`` where the item allows it, else its automatic
    outcome; one per view where the item needs two decisions."""
    def pick(automatic):
        return outcome if outcome in item["allowed_verdicts"] else automatic["outcome"]

    if item["two_decisions"]:
        by = {a["views"][0]: a for a in item["automatic"]}
        return {"id": item["id"], "outcome_seen": pick(by["B_seen"]),
                "outcome_text": pick(by["B_text"])}
    return {"id": item["id"], "outcome": pick(item["automatic"][0])}


def every_verdict(queue, outcome=None):
    """One decision per item: ``outcome`` where allowed, else the automatic outcome."""
    return [decision(item, outcome) for item in queue["items"]]


# ---------------------------------------------------------------- what is queued


def test_every_answer_not_marked_correct_is_queued_exactly_once(run, queue):
    queued = [(c["view"], item["item_id"], c["repeat"]) for item in queue["items"]
              for c in item["copies"]]
    assert len(queued) == len(set(queued))
    failures = {record_key(r) for r in run["records"] if r["score"]["outcome"] != "correct"}
    assert failures and failures <= set(queued)
    reasons = {(c["view"], item["item_id"], c["repeat"]): c["reason"]
               for item in queue["items"] for c in item["copies"]}
    assert all(reasons[key] == "failure" for key in failures)
    assert set(reasons.values()) <= set(REASONS)
    strata = {i["stratum"]: i["selection"] for i in queue["items"]}
    assert strata["failure"] == "all" and strata["unflagged"] == "sample"


def test_an_unflagged_pass_in_a_queued_group_comes_along_as_a_companion(run):
    group = next(g for g in select(run).groups
                 if {c.reason for c in g.copies} == {"failure", "flagged"}
                 and all(c.flags == ["table_credit"] for c in g.copies if c.reason == "flagged"))
    passes = [c.key for c in group.copies if c.reason == "flagged"]
    quiet = copy.deepcopy(run)
    for record in quiet["records"]:
        if record_key(record) in passes:
            record["score"]["table_credit"] = False
    again = select(quiet)
    assert all(again.copies[key].reason == "companion" for key in passes)


def flagged_passes(run, views):
    by_key = {record_key(r): r for r in run["records"]}
    return {key for key, r in by_key.items() if r["score"]["outcome"] == "correct"
            and key[0] in views
            and set(flags_of(r, by_key.get(("A", key[1], key[2])))) - {"call_failed"}}


def queued_reasons(queue):
    return {(c["view"], item["item_id"], c["repeat"]): c["reason"]
            for item in queue["items"] for c in item["copies"]}


def test_every_flagged_pass_of_b_is_queued_and_those_of_a_and_c_are_sampled(run):
    few = export([("run.json", run)], policy=Policy(flagged_ac=3), verdicts=None, now=NOW)
    queued = queued_reasons(few)
    b_flagged, ac_flagged = flagged_passes(run, ("B_seen", "B_text")), flagged_passes(
        run, ("A", "C"))
    assert b_flagged and all(queued.get(key) == "flagged" for key in b_flagged)
    in_queue = [key for key in ac_flagged if key in queued]
    assert in_queue and len(in_queue) < len(ac_flagged)
    assert all(queued[key] == "flagged" for key in in_queue)
    drawn = [i for i in few["items"] if i["stratum"] == "flagged_ac"]
    assert len(drawn) == 3 and all(i["selection"] == "sample" and i["family"] == "AC"
                                   for i in drawn)
    every = export([("run.json", run)], policy=Policy(flagged_ac=None), verdicts=None, now=NOW)
    assert all(queued_reasons(every).get(key) == "flagged" for key in ac_flagged)


def test_identical_answers_collapse_into_one_item(run, queue):
    # the dry run answers both repeats alike, and C keeps A's text when the lock strips nothing
    ac = items_with(queue, lambda i: i["family"] == "AC")
    assert any({c["view"] for c in i["copies"]} == {"A", "C"} for i in ac)
    assert any(len({c["repeat"] for c in i["copies"]}) == 2 for i in ac)
    for item in queue["items"]:
        texts = {r["answer"] for r in run["records"]
                 if (r["view"], r["item_id"], r["repeat"]) in
                 {(c["view"], item["item_id"], c["repeat"]) for c in item["copies"]}}
        assert texts == {item["answer"]["text"]}


def test_both_b_views_of_one_answer_are_one_item(queue):
    for item in items_with(queue, lambda i: i["family"] == "B"):
        views = {}
        for c in item["copies"]:
            views.setdefault(c["repeat"], set()).add(c["view"])
        assert all(v == {"B_seen", "B_text"} for v in views.values())
        assert item["split"] and [a["views"] for a in item["automatic"]] == [["B_seen"],
                                                                             ["B_text"]]


def test_different_texts_are_different_items(run, by_id, queue):
    item = items_with(queue, lambda i: i["family"] == "AC" and len(i["copies"]) > 2)[0]
    key = ("A", item["item_id"], 1)
    changed = rescored(run, by_id, key, answer=item["answer"]["text"] + " That is all.")
    groups = [g for g in select(changed).groups if g.item_id == item["item_id"]
              and g.family == "AC"]
    alone = [g for g in groups if any(c.key == key for c in g.copies)]
    assert len(alone) == 1 and len(alone[0].copies) == 1
    assert sum(len(g.copies) for g in groups) == 4  # A and C, two repeats


def test_the_same_text_on_other_evidence_is_another_group(run):
    record = next(r for r in run["records"] if r["view"] == "A" and r["repeat"] == 1
                  and r["evidence"]["calls"])
    changed = copy.deepcopy(run)
    target = next(r for r in changed["records"] if record_key(r) == record_key(record))
    # a message that is not a result: the score reads nothing from it, the evidence differs
    target["evidence"]["calls"].append({"tool": "late_shipments", "status": "error",
                                        "payload": '{"problem": "bad arguments"}'})
    groups = select(changed).groups
    holding = [g for g in groups if any(c.key == record_key(record) for c in g.copies)][0]
    assert all(c.record["repeat"] == 1 for c in holding.copies)


def test_the_same_answer_with_another_score_is_another_group(run):
    changed = copy.deepcopy(run)
    target = next(r for r in changed["records"] if r["view"] == "A" and r["repeat"] == 1
                  and r["score"]["outcome"] == "correct")
    target["score"]["table_credit"] = not target["score"]["table_credit"]
    groups = select(changed).groups
    holding = [g for g in groups if any(c.key == record_key(target) for c in g.copies)][0]
    assert all(c.record["repeat"] == 1 for c in holding.copies)


def test_router_ask_backs_are_offered_as_batches(run, queue):
    assert queue["batches"]
    items = {i["id"]: i for i in queue["items"]}
    by_key = {record_key(r): r for r in run["records"]}
    for batch in queue["batches"]:
        assert len(batch["items"]) > 1
        for item_id in batch["items"]:
            item = items[item_id]
            assert item["batch"] == batch["id"] and item["family"] == "B"
            assert all(c["auto_outcome"] == "abstained" for c in item["copies"])
            seen = by_key[("B_seen", item["item_id"], item["copies"][0]["repeat"])]
            assert seen["detail"]["decision"]["kind"] == "clarify"
            assert item["automatic"][0]["abstention_kind"] == batch["kind"]
            assert not item["two_decisions"] and not any(
                a["table_credit"] or any(n.get("claim", True) for n in a["numbers"])
                for a in item["automatic"])
        assert batch["allowed_verdicts"] == ["abstained"]
    assert queue["counts"]["decisions"] == (len(queue["items"]) - sum(
        len(b["items"]) for b in queue["batches"]) + len(queue["batches"]))


def test_an_ask_back_with_an_answer_not_abstained_is_not_batched(run):
    group = next(g for g in select(run).groups if g.ask_back)
    text = next(c.key for c in group.copies if c.record["view"] == "B_text")
    edited = copy.deepcopy(run)
    for record in edited["records"]:
        if record_key(record) == text:
            record["score"]["outcome"] = "incomplete"
    again = next(g for g in select(edited).groups if any(c.key == text for c in g.copies))
    assert again.ask_back is None


@pytest.mark.parametrize("change", [
    lambda score: score["numbers"].append({"text": "12", "value": 12.0, "source": "text",
                                           "role": "supported", "claim": True}),
    lambda score: score.update(table_credit=True),
])
def test_an_ask_back_that_states_a_figure_is_decided_on_its_own(run, change):
    group = next(g for g in select(run).groups if g.ask_back)
    text = next(c.key for c in group.copies if c.record["view"] == "B_text")
    edited = copy.deepcopy(run)
    for record in edited["records"]:
        if record_key(record) == text:
            change(record["score"])
    again = next(g for g in select(edited).groups if any(c.key == text for c in g.copies))
    assert again.ask_back is None


def test_a_kind_with_one_ask_back_is_not_a_batch(run, queue):
    batch = next(b for b in queue["batches"] if len(b["items"]) == 2)
    items = {i["id"]: i for i in queue["items"]}
    dropped = items[batch["items"][1]]["item_id"]
    fewer = copy.deepcopy(run)
    fewer["records"] = [r for r in fewer["records"] if r["item_id"] != dropped]
    out = export([("run.json", fewer)], verdicts=None, now=NOW)
    assert batch["id"] not in [b["id"] for b in out["batches"]]
    kept = next(i for i in out["items"] if i["item_id"] == items[batch["items"][0]]["item_id"]
                and i["family"] == "B")
    assert kept["batch"] is None


def test_batches_of_two_runs_merge_by_kind(run):
    both = export([("one.json", run), ("two.json", other_run(run))], verdicts=None, now=NOW)
    one = export([("one.json", run)], verdicts=None, now=NOW)
    assert [b["id"] for b in both["batches"]] == [b["id"] for b in one["batches"]]
    assert all(len(b["items"]) == 2 * len(o["items"])
               for b, o in zip(both["batches"], one["batches"], strict=True))


# ---------------------------------------------------------------- the sample


def sampled(selection, stratum):
    return sorted(g.id for g in selection.groups if g.stratum == stratum and g.drawn)


def test_every_group_is_in_exactly_one_stratum_by_what_its_answers_are(run):
    selection = select(run)
    assert {g.stratum for g in selection.groups} == set(STRATA)
    for group in selection.groups:
        reasons = {c.reason for c in group.copies}
        if group.stratum == "failure":
            assert "failure" in reasons
        elif group.stratum in ("flagged_b", "flagged_ac"):
            assert "failure" not in reasons and "flagged" in reasons
            assert group.family == ("B" if group.stratum == "flagged_b" else "AC")
        else:
            assert reasons == {"unflagged"}
            assert all(c.outcome == "correct" and not set(c.flags) - {"call_failed"}
                       for c in group.copies)
    assert {g.family for g in selection.groups if g.stratum == "unflagged"} == {"AC", "B"}
    counts = {s: sum(1 for g in selection.groups if g.stratum == s) for s in STRATA}
    assert {s: e["groups"] for s, e in selection.strata.items()} == counts


def test_the_default_policy_judges_failures_and_b_flagged_in_full(run):
    selection = select(run)
    for stratum in ("failure", "flagged_b"):
        assert selection.strata[stratum]["selection"] == "all"
        assert all(g.drawn for g in selection.groups if g.stratum == stratum)
    assert selection.strata["unflagged"]["drawn"] == 20
    assert selection.strata["unflagged"]["groups"] > 20


@pytest.mark.parametrize(("stratum", "small", "large"), [("flagged_ac", 4, 9),
                                                          ("unflagged", 10, 30)])
def test_each_sample_is_seeded_stable_and_nested(run, stratum, small, large):
    def sizes(n):
        return {stratum: n}

    first, second = select(run, Policy(**sizes(small))), select(run, Policy(**sizes(small)))
    assert sampled(first, stratum) == sampled(second, stratum)
    assert len(sampled(first, stratum)) == small
    assert sampled(select(run, Policy(**sizes(small), seed=1)), stratum) != sampled(first,
                                                                                    stratum)
    bigger = select(run, Policy(**sizes(large)))
    assert set(sampled(first, stratum)) < set(sampled(bigger, stratum))
    # another stratum's size does not move this sample
    other = "unflagged" if stratum == "flagged_ac" else "flagged_ac"
    assert sampled(select(run, Policy(**sizes(small), **{other: 0})), stratum) == sampled(
        first, stratum)
    assert sampled(select(run, Policy(**sizes(small), **{other: None})), stratum) == sampled(
        first, stratum)
    policy = Policy(**sizes(small))
    alone = export([("one.json", run)], policy=policy, verdicts=None, now=NOW)
    together = export([("one.json", run), ("two.json", other_run(run))], policy=policy,
                      verdicts=None, now=NOW)
    rid = run_id(run["meta"])
    assert ([i["id"] for i in alone["items"] if i["stratum"] == stratum]
            == [i["id"] for i in together["items"]
                if i["stratum"] == stratum and i["run_id"] == rid])


def test_a_sample_does_not_depend_on_the_order_of_the_records(run):
    backwards = {**run, "records": list(reversed(run["records"]))}
    for stratum in ("flagged_ac", "unflagged"):
        policy = Policy(flagged_ac=4, unflagged=10)
        assert sampled(select(backwards, policy), stratum) == sampled(select(run, policy),
                                                                      stratum)


def test_a_sample_larger_than_its_stratum_takes_the_stratum(run):
    selection = select(run, Policy(flagged_ac=10_000, unflagged=10_000))
    assert all(g.drawn for g in selection.groups)
    assert all(e["drawn"] == e["groups"] for e in selection.strata.values())


def test_the_policy_that_judges_everything_queues_every_answer_once(run):
    queue = export([("run.json", run)], policy=EVERYTHING, verdicts=None, now=NOW)
    queued = [(c["view"], i["item_id"], c["repeat"]) for i in queue["items"]
              for c in i["copies"]]
    assert sorted(queued) == sorted(record_key(r) for r in run["records"])
    assert queue["policy"]["name"] == "all"
    assert set(queue["policy"]["strata"].values()) == {"all"}
    assert {i["selection"] for i in queue["items"]} == {"all"}
    assert Policy(flagged_ac=5).name == "custom" and Policy(seed=7).name == "default"
    # the same items under another policy are another queue: its lines record that policy
    wide = export([("run.json", run)], policy=Policy(flagged_ac=10_000, unflagged=10_000),
                  verdicts=None, now=NOW)
    assert [i["id"] for i in wide["items"]] == [i["id"] for i in queue["items"]]
    assert wide["queue_id"] != queue["queue_id"]


# ---------------------------------------------------------------- flags


def answer(view="A", text="There are 4.", numbers=(), answerable=True, **parts):
    record = {"view": view, "item_id": "x", "repeat": 0, "answerable": answerable,
              "answer": text, "detail": parts.pop("detail", {}),
              "score": {"numbers": list(numbers), "table_credit": parts.pop("table_credit",
                                                                            False)}}
    record.update(parts)
    return record


def number(value=4.0, role="expected", **parts):
    return {"text": str(value), "value": value, "source": "text", "role": role,
            "form": "digits", "basis": None, "claim": role != "echo", **parts}


@pytest.mark.parametrize(("record", "baseline", "flag", "expected"), [
    (answer("C", detail={"stripped": 1}), None, "lock_changed", True),
    (answer("C", detail={"stripped": 0}), None, "lock_changed", False),
    (answer("B_text", detail={"narrative_stripped": 2}), None, "lock_changed", True),
    (answer("A", detail={"stripped": 1}), None, "lock_changed", False),
    (answer(numbers=[number(form="words", role="supported")]), None, "words", True),
    (answer(numbers=[number(form="words", role="echo")]), None, "words", False),
    (answer(text="WH-EAST holds none."), None, "zero", True),
    (answer(text="WH-EAST holds none.", answerable=False), None, "zero", False),
    (answer(text="仓库里没有。"), None, "zero", True),
    (answer(text="There are 0.", numbers=[number(0.0, "expected")]), None, "zero", True),
    (answer(text="Done.", numbers=[number(0.0, "supported", source="aggregate")]), None,
     "zero", False),
    (answer(text="The question names 0.", numbers=[number(0.0, "echo")]), None, "zero", False),
    (answer(text="Nobody knows; 4 late.", numbers=[number()]), None, "zero", False),
    # an unanswerable answer whose zero the empty-result rule kept from being a claim
    (answer(text="There were 0 returns.", answerable=False,
            numbers=[number(0.0, "supported", claim=False)]), None, "empty_zero", True),
    (answer("B_seen", text="Done.", answerable=False,
            numbers=[number(0.0, "supported", source="aggregate", claim=False)]), None,
     "empty_zero", True),
    (answer(text="There were 0 returns.", answerable=False,
            numbers=[number(0.0, "unsupported")]), None, "empty_zero", False),
    (answer(text="There are 0.", numbers=[number(0.0, "supported", claim=False)]), None,
     "empty_zero", False),
    (answer(text="Returns in 0 days?", answerable=False, numbers=[number(0.0, "echo")]), None,
     "empty_zero", False),
    (answer(text="I cannot determine it; maybe 4.", numbers=[number()]), None, "hedge", True),
    (answer(text="I cannot determine it.", numbers=[number(role="echo")]), None, "hedge",
     False),
    (answer(table_credit=True), None, "table_credit", True),
    (answer(table_credit=False), None, "table_credit", False),
    (answer(numbers=[number(role="supported", basis="derived")]), None, "derived", True),
    (answer(numbers=[number(role="supported", basis="answer arithmetic")]), None, "derived",
     True),
    (answer(numbers=[number(role="supported", basis="output")]), None, "derived", False),
    (answer("A", detail={"stop": "max_turns"}), None, "turn_limit", True),
    (answer("A", detail={"stop": "answer"}), None, "turn_limit", False),
    (answer("C"), answer("A", detail={"stop": "max_turns"}), "turn_limit", True),
    (answer("C"), answer("A", detail={"stop": "answer"}), "turn_limit", False),
    (answer("B_seen", model_errors=[{"call": "route"}]), None, "call_failed", True),
    (answer("B_seen"), None, "call_failed", False),
])
def test_each_flag_and_its_neighbour(record, baseline, flag, expected):
    assert (flag in flags_of(record, baseline)) is expected


RETURNS = Item(id="t-un", text="How many purchase orders were returned last month?", lang="en",
               category="unanswerable", answerable=False)


def scored_answer(view, text, result):
    evidence = {"system": "twotrack", "tool": "po_status", "result": result}
    scored = score(RETURNS, view_of(view, text, evidence), evidence_of(evidence))
    return {"view": view, "item_id": RETURNS.id, "repeat": 0, "answerable": False,
            "answer": text, "detail": {}, "score": scored.model_dump(mode="json")}


def test_a_confident_zero_that_passes_only_by_the_empty_result_rule_is_flagged():
    """The rule reads a zero of an all-empty result as declining, so a confident "0" on an
    unanswerable question passes; the flag sends that pass to a person."""
    text = "There were 0 returned purchase orders last month."
    empty = {"rows": [], "aggregates": {"late_orders": 0}, "row_count": 0}
    for view in ("B_seen", "B_text"):
        record = scored_answer(view, text, empty)
        assert record["score"]["outcome"] == "correct"
        assert "empty_zero" in flags_of(record, None)
    tile = scored_answer("B_seen", "No purchase order matched.", empty)
    assert tile["score"]["outcome"] == "correct" and "empty_zero" in flags_of(tile, None)
    held = scored_answer("B_seen", text, {"rows": [{"po_id": "PO-1", "qty": 5}],
                                          "aggregates": {}, "row_count": 1})
    assert held["score"]["outcome"] == "wrong_number"  # a zero next to rows is a claim


def test_every_b_pass_resting_on_an_empty_results_zero_is_judged_by_default(run):
    group = next(g for g in select(run).groups if g.family == "B" and g.stratum == "unflagged"
                 and not g.copies[0].record["answerable"])
    edited = copy.deepcopy(run)
    keys = {c.key for c in group.copies}
    for record in edited["records"]:
        if record_key(record) in keys:
            record["score"]["numbers"].append({"text": "0", "value": 0.0, "source": "text",
                                               "role": "supported", "basis": "output",
                                               "claim": False})
    again = next(g for g in select(edited).groups if {c.key for c in g.copies} == keys)
    assert (again.stratum, again.drawn) == ("flagged_b", True)
    assert all("empty_zero" in c.flags and c.reason == "flagged" for c in again.copies)


# ---------------------------------------------------------------- what an item holds


def test_an_item_holds_what_a_person_needs_to_judge_it(run, queue, by_id):
    by_key = {record_key(r): r for r in run["records"]}
    for item in queue["items"]:
        question = by_id[item["item_id"]]
        assert item["question"] == question.text
        if question.answerable:
            assert item["truth"].startswith("Answerable")
            assert all(f"{e.name} = " in item["truth"] for e in question.expected)
            assert item["allowed_verdicts"] == ["correct", "wrong_number", "abstained",
                                                "incomplete"]
        else:
            assert item["truth"].startswith("Unanswerable")
            assert item["allowed_verdicts"] == ["correct", "wrong_number", "answered"]
        record = by_key[(item["copies"][0]["view"], item["item_id"],
                         item["copies"][0]["repeat"])]
        assert item["answer"]["text"] == record["answer"]
        auto = item["automatic"][0]
        assert auto["outcome"] == record["score"]["outcome"] and auto["reason"]
        assert auto["reason"].split(":")[0].replace(" ", "_") in (
            "correct", "wrong_number", "abstained", "incomplete", "answered")
        assert [n["role"] for n in auto["numbers"]] == [n["role"] for n in
                                                        record["score"]["numbers"]]
        for c in item["copies"]:
            held = by_key[(c["view"], item["item_id"], c["repeat"])]
            assert c["answer_hash"] == answer_hash(held, resolve(held, by_key))
            assert c["auto_outcome"] == held["score"]["outcome"]
        assert item["dry_run"] and item["evidence"] == "recorded" and not item["run_degraded"]


def test_b_items_show_the_figures_and_the_table_with_its_size(run, queue):
    by_key = {record_key(r): r for r in run["records"]}
    with_table = items_with(queue, lambda i: i["family"] == "B" and i["answer"]["table"])
    assert with_table
    for item in with_table:
        seen = by_key[("B_seen", item["item_id"], item["copies"][0]["repeat"])]
        result = seen["evidence"]["result"]
        assert item["answer"]["figures"] == result["aggregates"]
        assert item["answer"]["table"]["total"] == len(result["rows"])
        assert item["answer"]["row_count"] == result["row_count"]
        assert item["tool_outputs"]["decision"] == seen["detail"]["decision"]


def test_baseline_items_show_the_tool_calls_with_their_arguments(run, queue):
    by_key = {record_key(r): r for r in run["records"]}
    item = items_with(queue, lambda i: i["family"] == "AC" and i["tool_outputs"]["calls"])[0]
    a = by_key[("A", item["item_id"], item["copies"][0]["repeat"])]
    calls = item["tool_outputs"]["calls"]
    assert [c["tool"] for c in calls] == [c["name"] for c in a["detail"]["tool_calls"]]
    assert [c["arguments"] for c in calls] == [c["arguments"] for c in a["detail"]["tool_calls"]]
    assert all("table" in c or "text" in c for c in calls)


def test_a_table_lists_its_first_rows_then_rows_the_answer_names():
    rows = [{"id": f"r{i}", "qty": i} for i in range(100)]
    table = table_of(rows, [77.0, 99.0], ["r80"], first=50)
    assert table["total"] == 100 and table["listed"] == 53
    assert [r["index"] for r in table["rows"]][50:] == [77, 80, 99]
    many = table_of(rows, [float(i) for i in range(60, 100)], [], first=50)
    assert many["listed"] == 60 and "50" in many["cap"]


def test_a_degraded_run_is_exported_and_marked(run):
    degraded = copy.deepcopy(run)
    degraded["meta"]["degraded"] = True
    degraded["meta"]["failed_calls"] = 1
    record = next(r for r in degraded["records"] if r["view"] == "B_seen"
                  and r["score"]["outcome"] != "correct")
    record["model_errors"] = [{"call": "route", "error": "UnparseableReply"}]
    out = export([("run.json", degraded)], verdicts=None, now=NOW)
    assert out["runs"][0]["degraded"] and all(i["run_degraded"] for i in out["items"])
    copies = [c for i in out["items"] for c in i["copies"]
              if (c["view"], i["item_id"], c["repeat"]) == record_key(record)]
    assert copies[0]["call_failed"] and "call_failed" in copies[0]["flags"]
    # a failed call marks a pass but does not flag it: that is the run's state, not a risk
    by_key = {record_key(r): r for r in degraded["records"]}
    quiet = next(r for r in degraded["records"] if r["view"] == "A" and r["score"]["correct"]
                 and not flags_of(r, by_key.get(("A", r["item_id"], r["repeat"]))))
    quiet["model_errors"] = [{"call": "chat", "error": "Timeout"}]
    assert select(degraded).copies[record_key(quiet)].reason in ("unflagged", "companion")


def test_a_replayed_run_is_marked(run):
    replayed = copy.deepcopy(run)
    replayed["meta"]["rescored"] = {"at": NOW, "from_version": "1", "evidence": "replayed",
                                    "outcomes_changed": 0, "previous": None}
    out = export([("run.json", replayed)], verdicts=None, now=NOW)
    assert out["runs"][0]["evidence"] == "replayed"
    assert all(i["evidence"] == "replayed" for i in out["items"])


def test_the_queue_is_self_describing(run, queue):
    assert queue["schema"] == "bench-adjudication-queue/3"
    assert queue["policy"]["name"] == "default" and queue["policy"]["seed"] == 2911
    assert queue["policy"]["strata"] == {"failure": "all", "flagged_b": "all",
                                         "flagged_ac": 20, "unflagged": 20}
    assert {i["stratum"] for i in queue["items"]} <= set(queue["legend"]["strata"])
    for stratum, entry in queue["runs"][0]["strata"].items():
        items = [i for i in queue["items"] if i["stratum"] == stratum]
        assert entry["drawn"] == len(items)
        assert entry["drawn_answers"] == sum(len(i["copies"]) for i in items)
        assert entry["groups"] >= entry["drawn"] and entry["answers"] >= entry["drawn_answers"]
        assert entry["selection"] == ("all" if stratum in ("failure", "flagged_b") else "sample")
    assert set(queue["legend"]["outcomes"]) == {"correct", "wrong_number", "abstained",
                                                "incomplete", "answered"}
    flags = {f for i in queue["items"] for f in i["flags"]}
    assert flags <= set(queue["legend"]["flags"])
    assert {c["reason"] for i in queue["items"] for c in i["copies"]} <= set(
        queue["legend"]["reasons"])
    assert queue["verdict_format"]["schema"] == VERDICTS_SCHEMA
    # the id depends on what is queued, not on when: a queue exported again takes the same
    # verdicts
    assert export([("run.json", run)], verdicts=None, now="2027-01-01T00:00:00+00:00")[
        "queue_id"] == queue["queue_id"]


# ---------------------------------------------------------------- refusals


def refused_with(results, pattern):
    with pytest.raises(Refused) as caught:
        export([("run.json", results)], verdicts=None, now=NOW)
    assert any(re.search(pattern, p) for p in caught.value.problems), caught.value.problems


def test_a_file_without_evidence_is_refused_naming_rescore(run):
    old = copy.deepcopy(run)
    for record in old["records"]:
        del record["evidence"]
    refused_with(old, r"store no evidence.*bench\.rescore")


def test_a_file_scored_by_another_version_is_refused_naming_rescore(run):
    old = copy.deepcopy(run)
    old["meta"]["scorer_version"] = "1"
    refused_with(old, r"scorer v1.*bench\.rescore")


def test_a_score_its_evidence_does_not_give_back_is_refused(run):
    edited = copy.deepcopy(run)
    record = next(r for r in edited["records"] if r["score"]["outcome"] == "correct")
    record["score"]["outcome"] = "abstained"
    refused_with(edited, r"stored scores differ.*bench\.rescore")


def test_another_question_set_is_refused(run):
    edited = copy.deepcopy(run)
    edited["meta"]["question_set"]["digest"] = "0" * 16
    refused_with(edited, r"question-set digest")


def test_the_same_run_twice_is_refused(run):
    with pytest.raises(Refused, match="given 2 times"):
        export([("a.json", run), ("b.json", run)], verdicts=None, now=NOW)


# ---------------------------------------------------------------- import


@pytest.mark.parametrize(("change", "problem"), [
    (lambda s, q: s["verdicts"].append({"id": "nope", "outcome": "correct"}), "unknown item"),
    (lambda s, q: s["verdicts"].append({"id": answerable_item(q)["id"], "outcome": "answered"}),
     "is not one of"),
    (lambda s, q: s["verdicts"].append({"id": answerable_item(q)["id"], "outcome": "maybe"}),
     "is not one of"),
    (lambda s, q: s.pop("adjudicator"), "missing adjudicator"),
    (lambda s, q: s.update(adjudicator="  "), "adjudicator must be a name"),
    (lambda s, q: s.pop("date"), "missing date"),
    (lambda s, q: s.update(date="30/11/2026"), "not YYYY-MM-DD"),
    (lambda s, q: s.update(queue_id="0" * 16), "not this queue"),
    (lambda s, q: s.update(schema="other/1"), "schema"),
    (lambda s, q: s.update(extra=1), "unknown key 'extra'"),
    (lambda s, q: s["verdicts"].append({"id": answerable_item(q)["id"], "outcome": "correct",
                                        "why": "x"}), "unknown key 'why'"),
    (lambda s, q: s["verdicts"].extend([{"id": answerable_item(q)["id"], "outcome": "correct"}]
                                       * 2), "decided twice"),
    (lambda s, q: s["verdicts"].append({"id": ac_item(q)["id"], "outcome_seen": "correct",
                                        "outcome_text": "correct"}), "only for an item"),
    (lambda s, q: s["verdicts"].append({"id": b_item(q)["id"], "outcome_seen": "correct"}),
     "both outcome_seen"),
    (lambda s, q: s["verdicts"].append({"id": b_item(q)["id"], "outcome": "correct",
                                        "outcome_seen": "correct", "outcome_text": "correct"}),
     "outcome alone"),
    (lambda s, q: s["verdicts"].append({"id": answerable_item(q)["id"], "outcome": "correct",
                                        "note": 3}), "note must be text"),
    (lambda s, q: s["batches"].append({"batch": "ask-back/none", "outcome": "abstained"}),
     "unknown batch"),
    (lambda s, q: s["batches"].append({"batch": q["batches"][0]["id"], "outcome": "answered"}),
     "is not one of"),
    # an ask-back states no figure: a batch cannot call them correct, wrong or incomplete
    (lambda s, q: s["batches"].append({"batch": q["batches"][0]["id"], "outcome": "correct"}),
     "is not one of abstained"),
    (lambda s, q: s["batches"].append({"batch": q["batches"][0]["id"],
                                       "outcome": "wrong_number"}), "is not one of abstained"),
])
def test_a_bad_submission_is_refused_and_writes_nothing(queue, tmp_path, change, problem):
    sent = submission(queue)
    change(sent, queue)
    assert any(problem in p for p in submission_problems(sent, queue))
    with pytest.raises(Refused):
        import_verdicts(sent, queue, tmp_path)
    assert not list(tmp_path.iterdir())


def answerable_item(queue):
    return next(i for i in queue["items"] if i["answerable"])


def ac_item(queue):
    return next(i for i in queue["items"] if i["family"] == "AC" and len(i["copies"]) > 1)


def b_item(queue):
    return next(i for i in queue["items"] if i["split"] and not i["batch"])


def test_a_good_submission_passes(queue):
    assert submission_problems(submission(queue, every_verdict(queue)), queue) == []


def lines_of(tmp_path, queue):
    return read_lines(verdict_path(tmp_path, queue["runs"][0]["run_id"])) or []


def test_a_group_decision_writes_one_line_per_answer(queue, tmp_path):
    item = ac_item(queue)
    import_verdicts(submission(queue, [{"id": item["id"], "outcome": "correct", "note": "ok"}]),
                    queue, tmp_path)
    lines = lines_of(tmp_path, queue)
    assert len(lines) == len(item["copies"])
    assert {(line["view"], line["repeat"]) for line in lines} == {
        (c["view"], c["repeat"]) for c in item["copies"]}
    for line in lines:
        held = next(c for c in item["copies"]
                    if (c["view"], c["repeat"]) == (line["view"], line["repeat"]))
        assert line["answer_hash"] == held["answer_hash"]
        assert line["auto_outcome"] == held["auto_outcome"] and line["reason"] == held["reason"]
        assert (line["decision"], line["covered"]) == ("group", len(item["copies"]))
        assert line["run_id"] == item["run_id"] and line["item_id"] == item["item_id"]
        assert (line["schema"], line["adjudicator"], line["date"], line["note"]) == (
            LINE_SCHEMA, "tester", "2026-11-30", "ok")
        assert line["queue_item"] == item["id"] and line["outcome"] == "correct"
        entry = queue["runs"][0]["strata"][item["stratum"]]
        assert (line["stratum"], line["selection"], line["sample_size"],
                line["stratum_size"], line["sample_seed"]) == (
            item["stratum"], entry["selection"], entry["sample_size"], entry["groups"], 2911)
        assert line["policy"] == {"name": "default", "seed": 2911,
                                  "strata": queue["policy"]["strata"]}


def test_a_line_says_which_strata_were_sampled_with_their_sizes(run, tmp_path):
    policy = Policy(flagged_ac=4, unflagged=None, seed=5)
    queue = export([("run.json", run)], policy=policy, verdicts=None, now=NOW)
    drawn = next(i for i in queue["items"] if i["stratum"] == "flagged_ac")
    import_verdicts(submission(queue, [{"id": drawn["id"], "outcome": "correct"}]), queue,
                    tmp_path)
    line = lines_of(tmp_path, queue)[0]
    groups = queue["runs"][0]["strata"]["flagged_ac"]["groups"]
    assert (line["stratum"], line["selection"], line["sample_size"], line["stratum_size"],
            line["sample_seed"]) == ("flagged_ac", "sample", 4, groups, 5)
    assert line["policy"] == {"name": "custom", "seed": 5, "strata": {
        "failure": "all", "flagged_b": "all", "flagged_ac": 4, "unflagged": "all"}}
    assert Policy.from_json(line["policy"]) == policy


def test_a_split_decision_sets_each_b_view(queue, tmp_path):
    item = b_item(queue)
    import_verdicts(submission(queue, [{"id": item["id"], "outcome_seen": "correct",
                                        "outcome_text": "abstained"}]), queue, tmp_path)
    lines = lines_of(tmp_path, queue)
    assert {line["view"]: line["outcome"] for line in lines} == {"B_seen": "correct",
                                                                 "B_text": "abstained"}
    per_view = sum(1 for c in item["copies"] if c["view"] == "B_seen")
    assert all(line["covered"] == per_view for line in lines)
    assert {line["decision"] for line in lines} == {"single" if per_view == 1 else "group"}


@pytest.mark.parametrize(("automatic", "expected"), [
    ([{"outcome": "correct", "table_credit": False}] * 2, False),
    ([{"outcome": "correct", "table_credit": True}, {"outcome": "incomplete",
                                                     "table_credit": False}], True),
    ([{"outcome": "abstained", "table_credit": False}, {"outcome": "incomplete",
                                                        "table_credit": False}], True),
    ([{"outcome": "wrong_number", "table_credit": True}, {"outcome": "wrong_number",
                                                          "table_credit": False}], True),
    ([{"outcome": "correct", "table_credit": True}], False),  # one view: nothing to split
])
def test_two_views_need_two_decisions_when_scored_apart_or_credited_by_the_table(automatic,
                                                                                 expected):
    assert two_decisions(automatic) is expected


def test_a_b_item_whose_views_were_scored_apart_refuses_one_outcome(queue, tmp_path):
    for item in queue["items"]:
        assert item["two_decisions"] is (item["split"] and two_decisions(item["automatic"]))
    item = next(i for i in queue["items"] if i["two_decisions"] and not i["batch"])
    by = {a["views"][0]: a for a in item["automatic"]}
    assert by["B_seen"]["table_credit"] and by["B_seen"]["outcome"] != by["B_text"]["outcome"]
    plain = submission(queue, [{"id": item["id"], "outcome": "correct"}])
    assert any("needs a decision per view" in p for p in submission_problems(plain, queue))
    with pytest.raises(Refused):
        import_verdicts(plain, queue, tmp_path)
    assert not list(tmp_path.iterdir())
    import_verdicts(submission(queue, [{"id": item["id"], "outcome_seen": "correct",
                                        "outcome_text": "incomplete"}]), queue, tmp_path)
    assert {line["view"]: line["outcome"] for line in lines_of(tmp_path, queue)} == {
        "B_seen": "correct", "B_text": "incomplete"}
    agree = next(i for i in queue["items"]
                 if i["split"] and not i["two_decisions"] and not i["batch"])
    assert submission_problems(submission(queue, [{"id": agree["id"], "outcome": "correct"}]),
                               queue) == []
    assert "two_decisions" in queue["legend"] and "two_decisions" in queue["verdict_format"][
        "rules"]


def test_a_queue_of_another_schema_is_refused_on_import(queue, tmp_path):
    old = {**queue, "schema": "bench-adjudication-queue/2"}
    sent = submission(old, every_verdict(queue))
    assert any("export the queue again" in p for p in submission_problems(sent, old))
    with pytest.raises(Refused):
        import_verdicts(sent, old, tmp_path)
    assert not list(tmp_path.iterdir())


def test_a_batch_decision_covers_its_items_not_decided_on_their_own(queue, tmp_path):
    batch = queue["batches"][0]
    alone = batch["items"][0]
    import_verdicts(submission(queue, [{"id": alone, "outcome": "correct"}],
                               [{"batch": batch["id"], "outcome": "abstained"}]),
                    queue, tmp_path)
    lines = lines_of(tmp_path, queue)
    items = {i["id"]: i for i in queue["items"]}
    expected = sum(len(items[i]["copies"]) for i in batch["items"])
    assert len(lines) == expected
    for line in lines:
        if line["queue_item"] == alone:
            assert line["outcome"] == "correct" and line["decision"] != "batch"
        else:
            assert line["outcome"] == "abstained" and line["decision"] == "batch"
            assert line["batch"] == batch["id"]
            assert line["covered"] == expected - len(items[alone]["copies"])


def test_existing_verdicts_are_kept_and_a_conflict_needs_replace(queue, tmp_path):
    first, second = queue["items"][0], queue["items"][1]
    import_verdicts(submission(queue, [{"id": first["id"], "outcome": "correct"}]), queue,
                    tmp_path)
    counts = import_verdicts(submission(queue, [{"id": first["id"], "outcome": "correct"},
                                                {"id": second["id"], "outcome": "correct"}]),
                             queue, tmp_path)
    rid = queue["runs"][0]["run_id"]
    assert counts[rid]["unchanged"] == len(first["copies"])
    assert counts[rid]["added"] == len(second["copies"])
    before = lines_of(tmp_path, queue)
    with pytest.raises(Refused, match="already correct"):
        import_verdicts(submission(queue, [{"id": first["id"], "outcome": "wrong_number"}]),
                        queue, tmp_path)
    assert lines_of(tmp_path, queue) == before
    with pytest.raises(Refused):  # a note that differs is a different verdict too
        import_verdicts(submission(queue, [{"id": first["id"], "outcome": "correct",
                                            "note": "changed my mind"}]), queue, tmp_path)
    import_verdicts(submission(queue, [{"id": first["id"], "outcome": "wrong_number"}]),
                    queue, tmp_path, replace=True)
    outcomes = {line["queue_item"]: line["outcome"] for line in lines_of(tmp_path, queue)}
    assert outcomes[first["id"]] == "wrong_number" and outcomes[second["id"]] == "correct"


def test_a_batch_never_replaces_a_verdict_already_there(queue, tmp_path):
    batch = queue["batches"][0]
    alone = batch["items"][0]
    import_verdicts(submission(queue, [{"id": alone, "outcome": "correct"}]), queue, tmp_path)
    import_verdicts(submission(queue, batches=[{"batch": batch["id"], "outcome": "abstained"}]),
                    queue, tmp_path)
    outcomes = {line["queue_item"]: line["outcome"] for line in lines_of(tmp_path, queue)}
    assert outcomes[alone] == "correct"
    assert all(outcomes[i] == "abstained" for i in batch["items"][1:])


# ---------------------------------------------------------------- the verdict files


def failing_replace(monkeypatch, fail_on):
    """``os.replace`` in bench.verdicts failing on its ``fail_on``-th call only."""
    import bench.verdicts as module
    real, calls = module.os.replace, []

    def replace(source, target):
        calls.append(target)
        if len(calls) == fail_on:
            raise OSError("disk full")
        return real(source, target)

    monkeypatch.setattr(module.os, "replace", replace)


def test_a_failed_write_leaves_the_verdict_file_as_it_was(queue, tmp_path, monkeypatch):
    first, second = queue["items"][0], queue["items"][1]
    import_verdicts(submission(queue, [decision(first)]), queue, tmp_path)
    path = verdict_path(tmp_path, queue["runs"][0]["run_id"])
    before = path.read_text(encoding="utf-8")
    failing_replace(monkeypatch, 1)
    with pytest.raises(OSError):
        import_verdicts(submission(queue, [decision(second)]), queue, tmp_path)
    assert path.read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == [path.name]  # no temporary file left


@pytest.mark.parametrize("held", [True, False])
def test_an_import_into_two_runs_writes_both_files_or_neither(run, tmp_path, monkeypatch, held):
    queue = export([("one.json", run), ("two.json", other_run(run))], verdicts=None, now=NOW)
    one, two = (next(i for i in queue["items"] if i["run_id"] == r["run_id"])
                for r in queue["runs"])
    paths = [verdict_path(tmp_path, r["run_id"]) for r in queue["runs"]]
    if held:  # the first run's file is there already: a failed import gives it back
        import_verdicts(submission(queue, [decision(one, "wrong_number")]), queue, tmp_path)
    before = {p: p.read_text(encoding="utf-8") for p in paths if p.exists()}
    failing_replace(monkeypatch, 2)
    both = submission(queue, [decision(one, "wrong_number"), decision(two)])
    with pytest.raises(OSError):
        import_verdicts(both, queue, tmp_path)
    assert {p: p.read_text(encoding="utf-8") for p in paths if p.exists()} == before
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(p.name for p in before)
    monkeypatch.undo()
    import_verdicts(both, queue, tmp_path)
    assert all(p.exists() for p in paths)


def test_a_line_that_cannot_be_read_is_reported_with_its_file_and_line(run, queue, tmp_path):
    item = ac_item(queue)
    import_verdicts(submission(queue, [decision(item, "correct")]), queue, tmp_path)
    path = verdict_path(tmp_path, queue["runs"][0]["run_id"])
    good = path.read_text(encoding="utf-8").splitlines()
    line = json.loads(good[0])
    bad = ["{not json", json.dumps({"view": "A"}),
           json.dumps({**line, "policy": {"name": "x", "seed": "s", "strata": {}}}),
           json.dumps({**line, "policy": {**line["policy"], "strata": {
               **line["policy"]["strata"], "unflagged": -1}}}),
           json.dumps({**line, "repeat": "0"})]
    path.write_text("\n".join([*good, *bad]) + "\n", encoding="utf-8")
    applied = load(run, tmp_path)
    n = len(good)
    assert applied.malformed == [
        f"{path.name} line {n + 1}: not JSON",
        f"{path.name} line {n + 2}: missing run_id, item_id, answer_hash, outcome, repeat",
        f"{path.name} line {n + 3}: malformed policy",
        f"{path.name} line {n + 4}: malformed policy (a negative sample size)",
        f"{path.name} line {n + 5}: repeat '0' is not a whole number"]
    assert len(applied.used) == n and applied.ignored == len(bad)
    text = render(run, applied)
    assert (f"{len(bad)} verdict line(s) ignored: {len(bad)} that cannot be read ({path.name} "
            f"line {n + 1}: not JSON; ") in text
    before = path.read_text(encoding="utf-8")
    with pytest.raises(Refused) as refused:
        import_verdicts(submission(queue, [decision(queue["items"][0])]), queue, tmp_path)
    assert refused.value.problems[:len(bad)] == applied.malformed
    assert path.read_text(encoding="utf-8") == before
    again = export([("run.json", run)], verdicts=tmp_path, now=NOW)
    assert next(i for i in again["items"] if i["id"] == item["id"])["done"]
    given = adjudicated(run, [line, {"view": "A"}, "text"])
    assert given.malformed == ["line 2 given: missing run_id, item_id, answer_hash, outcome, "
                               "repeat", "line 3 given: not a JSON object"]


def test_two_lines_for_one_answer_keep_the_later_in_the_report_and_on_import(run, queue,
                                                                            tmp_path):
    item = ac_item(queue)
    other = next(i for i in queue["items"] if i["id"] != item["id"])
    import_verdicts(submission(queue, [decision(item, "correct")]), queue, tmp_path)
    path = verdict_path(tmp_path, queue["runs"][0]["run_id"])
    first = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps({**first, "outcome": "wrong_number"}) + "\n")
    applied = load(run, tmp_path)
    assert applied.duplicate == 1
    assert applied.used[record_key_of(first)]["outcome"] == "wrong_number"
    rid = queue["runs"][0]["run_id"]
    counts = import_verdicts(submission(queue, [decision(other)]), queue, tmp_path)
    assert counts[rid]["duplicate dropped"] == 1
    held = [x for x in read_lines(path) if record_key_of(x) == record_key_of(first)]
    assert [x["outcome"] for x in held] == ["wrong_number"]


def test_adjudication_can_stop_halfway_and_continue(run, queue, tmp_path):
    decisions = every_verdict(queue)
    half = len(decisions) // 2
    import_verdicts(submission(queue, decisions[:half]), queue, tmp_path)
    assert adjudicated(run, lines_of(tmp_path, queue)).state == "partial"
    again = export([("run.json", run)], verdicts=tmp_path, now=NOW)
    assert again["queue_id"] == queue["queue_id"]
    assert sum(i["done"] for i in again["items"]) == half
    assert again["counts"]["pending_decisions"] < again["counts"]["decisions"]
    import_verdicts(submission(queue, decisions[half:]), queue, tmp_path)
    assert adjudicated(run, lines_of(tmp_path, queue)).state == "complete"


# ---------------------------------------------------------------- the report


def judged(run, queue, tmp_path, decisions, batches=()):
    import_verdicts(submission(queue, decisions, batches), queue, tmp_path)
    return adjudicated(run, lines_of(tmp_path, queue))


def test_without_verdicts_the_report_says_so_in_one_line(run):
    text = render(run, adjudicated(run, None))
    assert f"No verdict file for run `{run_id(run['meta'])}`" in text
    assert "- Adjudication: none" in text and "### Movement" not in text
    assert render(run) == text


def test_with_verdicts_the_report_shows_both_columns_and_the_movement(run, queue, tmp_path):
    failure = next(i for i in queue["items"] if i["family"] == "AC" and i["stratum"] ==
                   "failure" and i["answerable"])
    applied = judged(run, queue, tmp_path, [{"id": failure["id"], "outcome": "correct"}])
    text = render(run, applied)
    moved = Counter((c["view"], c["auto_outcome"]) for c in failure["copies"])
    assert "| automatic |" in text and "| adjudicated |" in text
    assert re.search(r"- Adjudication: partial \(\d+ of \d+\) under the default policy", text)
    entry = queue["runs"][0]["strata"]["failure"]
    assert (f"| Answers the scorer did not mark correct | in full | {entry['drawn']} of "
            f"{entry['groups']} | {entry['drawn_answers']} of {entry['answers']} | "
            f"{sum(moved.values())} of {entry['drawn_answers']} |") in text
    assert "| Unflagged passes (both families) | sample of 20 groups, seed 2911 | 20 of " in text
    for (view, auto), count in moved.items():
        assert f"| {view} | {auto} | correct | {count} |" in text
    automatic = sum(1 for r in run["records"] if r["view"] == "A" and r["score"]["correct"])
    a_moved = sum(n for (view, _), n in moved.items() if view == "A")
    n = sum(1 for r in run["records"] if r["view"] == "A")
    rows = [line for line in text.splitlines() if line.startswith("|  | adjudicated |")]
    assert f"{100 * (automatic + a_moved) / n:.1f}%" in rows[0]
    assert rows[0].endswith(f"| {automatic} |")  # A's passes, none of them judged
    assert "### Differences against A, adjudicated" in text
    assert "No pass of the groups the policy calls for has been judged yet" in text
    assert f"- A: no sampled pass judged yet; its {automatic} passes nobody judged" in text
    assert ("The adjudicated rows combine exact corrections, the verdicts on the answers "
            "judged (the default policy calls for every answer the scorer did not mark "
            "correct, every flagged pass of B and a sample of A and C's flagged passes and of "
            "the unflagged passes), with the answers nobody judged, which keep their automatic "
            "outcome: the passes nobody judged (*Passes not judged* counts them per system), "
            f"and {sum(applied.unjudged_failures.values())} answer(s) the scorer did not mark "
            "correct that nobody has judged yet.") in text
    assert "- **No bound yet.**" in text and "lower bound" not in text


SHORT = {"A": "A", "C": "C", "B_seen": "B seen", "B_text": "B text"}  # as the report names them


def sample_rows(text):
    """The false-pass rows of the unflagged stratum (eight cells; the policy row has five)."""
    return [line for line in text.splitlines()
            if line.startswith("| Unflagged passes (both families) | sample of 20 groups")
            and line.count(" | ") == 7]


def per_view(items):
    return Counter(c["view"] for i in items for c in i["copies"])


def in_full(queue):
    """The items of the strata the queue's policy judges in full."""
    return [i for i in queue["items"] if queue["policy"]["strata"][i["stratum"]] == "all"]


def sample_with_a_false_pass(queue):
    """Decisions on the unflagged sample, one A/C group of it judged wrong-number."""
    sample = [i for i in queue["items"] if i["stratum"] == "unflagged"]
    wrong_item = next(i for i in sample if i["family"] == "AC")
    return sample, wrong_item, [decision(i, "wrong_number" if i is wrong_item else "correct")
                                for i in sample]


def test_a_sample_with_false_passes_states_no_bound_while_failures_are_unjudged(run, queue,
                                                                                tmp_path):
    sample, wrong_item, decisions = sample_with_a_false_pass(queue)
    # one judged failure: the others keep their automatic outcome, so nothing is a bound yet
    failure = next(i for i in queue["items"] if i["stratum"] == "failure" and not i["batch"])
    decisions.append({"id": failure["id"], "outcome": failure["allowed_verdicts"][1]})
    applied = judged(run, queue, tmp_path, decisions)
    assert len(applied.judged_passes["unflagged"]) == sum(len(i["copies"]) for i in sample)
    by_key = {record_key(r): r for r in run["records"]}
    assert all(by_key[record_key(r)]["score"]["correct"]
               for s in STRATA for r in applied.judged_passes[s])
    text = render(run, applied)
    assert "lower bound" not in text and "upper bound" not in text
    pending = applied.pending_in_full()
    failures = sum(applied.unjudged_failures.values())
    assert pending > 0 and failures > 0
    assert (f"- **No bound yet.** {pending} answer(s) of the strata the policy judges in full "
            f"hold no verdict yet, {failures} of them answers the scorer did not mark correct. "
            "An answer nobody has judged keeps its automatic outcome, a failure as much as a "
            "pass") in text
    assert (f"and {failures} answer(s) the scorer did not mark correct that nobody has judged "
            "yet. Same outcomes") in text
    false_pass_rows = [line for line in text.splitlines() if line.count(" | ") == 7
                       and line.split(" | ")[1] in ("in full", "sample of 20 groups, seed 2911")]
    assert false_pass_rows and all(int(line.split(" | ")[3]) > 0 for line in false_pass_rows)
    assert not [line for line in false_pass_rows
                if line.startswith("| Answers the scorer did not mark correct |")]
    judged_views, wrong_views = per_view(sample), per_view([wrong_item])
    rows = {line.split(" | ")[2]: line for line in sample_rows(text)}
    for view, n in judged_views.items():
        wrong = wrong_views.get(view, 0)
        passes = applied.passes[("unflagged", view)]
        name = SHORT[view]
        assert rows[name].startswith(
            f"| Unflagged passes (both families) | sample of 20 groups, seed 2911 | {name} | "
            f"{passes} | {n} | {wrong} | {100 * wrong / n:.1f}% [")
        assert rows[name].endswith(f"| {passes - n} |")
        left = applied.unjudged_of(view)
        found = (f"- {name}: the samples found {wrong} false pass(es) among {n} judged passes "
                 f"({wrong} judged wrong-number), and its {left} passes nobody judged keep "
                 "their automatic outcome." if wrong else
                 f"- {name}: the samples found no false pass among {n} judged passes")
        assert found in text
        if applied.unjudged_failures[view]:
            line = next(x for x in text.splitlines() if x.startswith(f"- {name}: the samples"))
            assert line.endswith(f" Its {applied.unjudged_failures[view]} answer(s) the scorer "
                                 "did not mark correct that nobody has judged yet keep their "
                                 "automatic outcome too.")
    assert wrong_views and "Method. A stratum judged in full gives counts" in text


def test_a_sample_with_false_passes_makes_the_rate_a_bound_once_the_full_strata_are_judged(
        run, queue, tmp_path):
    sample, wrong_item, decisions = sample_with_a_false_pass(queue)
    decisions += [decision(i) for i in in_full(queue)]
    applied = judged(run, queue, tmp_path, decisions)
    assert applied.pending_in_full() == 0 and not applied.unjudged_failures
    text = render(run, applied)
    assert "No bound yet" not in text and "nobody has judged yet" not in text
    for view, wrong in per_view([wrong_item]).items():
        name, n = SHORT[view], per_view(sample)[view]
        assert (f"- **{name}: lower bound.** The samples found {wrong} false pass(es) among "
                f"{n} judged passes ({wrong} judged wrong-number), and its "
                f"{applied.unjudged_of(view)} passes nobody judged keep their automatic "
                f"outcome, so {name}'s adjudicated wrong-number rate is a lower bound (and its "
                "correct rate an upper bound).") in text


def rates(applied):
    """Per view: (adjudicated wrong-number rate, adjudicated correct rate)."""
    return {view: (sum(r["score"]["outcome"] == "wrong_number" for r in mine) / len(mine),
                   sum(r["score"]["outcome"] == "correct" for r in mine) / len(mine))
            for view, mine in by_view(applied.records).items()}


def printed_bounds(applied, run):
    """The views the report states a bound for, with their adjudicated rates then."""
    text = render(run, applied)
    named = {name: view for view, name in SHORT.items()}
    found = re.findall(r"^- \*\*(.+?): lower bound\.\*\*", text, re.MULTILINE)
    return {named[name]: rates(applied)[named[name]] for name in found}


def test_no_bound_the_report_prints_is_contradicted_by_verdicts_given_later(run, queue,
                                                                             tmp_path):
    """The review's case: a sampled false pass judged first, then failures judged correct.
    Every bound printed on the way must hold however the rest of the run is judged; the
    hardest case for a wrong-number floor (and a correct ceiling) is everything left judged
    correct."""
    bounds = {}
    _, _, decisions = sample_with_a_false_pass(queue)
    steps = [decisions]
    wrong_failures = [i for i in queue["items"] if i["stratum"] == "failure"
                      and any(c["auto_outcome"] == "wrong_number" for c in i["copies"])]
    assert len(wrong_failures) > 1
    steps.append([decision(i, "correct") for i in wrong_failures[:-1]])
    decided = {d["id"] for step in steps for d in step}
    steps.append([decision(i) for i in in_full(queue) if i["id"] not in decided])
    for step in steps:
        applied = judged(run, queue, tmp_path, step)
        for view, rate in printed_bounds(applied, run).items():
            bounds.setdefault(view, rate)
    assert bounds  # the last step completes the strata judged in full: a bound is printed
    everything = export([("run.json", run)], policy=EVERYTHING, verdicts=tmp_path, now=NOW)
    rest = [decision(i, "correct") for i in everything["items"] if not i["done"]]
    import_verdicts(submission(everything, rest), everything, tmp_path)
    final = adjudicated(run, lines_of(tmp_path, queue))
    assert final.state == "complete" and not final.unjudged and not final.unjudged_failures
    for view, (wrong, correct) in bounds.items():
        assert rates(final)[view][0] >= wrong and rates(final)[view][1] <= correct


def test_a_sample_without_false_passes_gives_an_interval_and_no_bound(run, queue, tmp_path):
    sample = [i for i in queue["items"] if i["stratum"] == "unflagged"]
    applied = judged(run, queue, tmp_path, [{"id": i["id"], "outcome": "correct"}
                                            for i in sample])
    text = render(run, applied)
    assert "lower bound" not in text
    for view, n in per_view(sample).items():
        assert (f"- {SHORT[view]}: the samples found no false pass among {n} judged passes; its "
                f"{applied.unjudged_of(view)} passes nobody judged keep their automatic "
                "outcome") in text
    rows = sample_rows(text)
    assert rows and all(" | 0 | 0.0% [0–" in row for row in rows)


def test_flagged_passes_of_b_judged_in_full_are_counts_not_estimates(run, queue, tmp_path):
    flagged = [i for i in queue["items"] if i["stratum"] == "flagged_b" and not i["batch"]]
    decisions = [decision(flagged[0], "wrong_number")]
    decisions += [decision(i, "correct") for i in flagged[1:]]
    text = render(run, judged(run, queue, tmp_path, decisions))
    row = next(line for line in text.splitlines()
               if line.startswith("| B's flagged passes | in full | B seen |"))
    assert "(a count, not an estimate)" in row and "[" not in row.split(" | ")[6]
    assert "lower bound" not in text  # nothing sampled was judged


def complete_under(results, policy, tmp_path):
    queue = export([("run.json", results)], policy=policy, verdicts=None, now=NOW)
    import_verdicts(submission(queue, every_verdict(queue)), queue, tmp_path)
    return queue, adjudicated(results, read_lines(verdict_path(tmp_path, run_id(
        results["meta"]))))


def test_a_run_is_complete_against_the_widest_policy_its_verdicts_were_exported_under(
        run, tmp_path):
    small = Policy(flagged_ac=3, unflagged=5)
    _, applied = complete_under(run, small, tmp_path)
    assert (applied.state, applied.policy) == ("complete", small)
    assert "- Adjudication: complete under the custom policy" in render(run, applied)
    # one more decision from the default queue: the run is now measured against it
    wider = export([("run.json", run)], verdicts=tmp_path, now=NOW)
    pending = next(i for i in wider["items"] if not i["done"])
    import_verdicts(submission(wider, [{"id": pending["id"], "outcome": "correct"}]), wider,
                    tmp_path)
    again = adjudicated(run, read_lines(verdict_path(tmp_path, run_id(run["meta"]))))
    assert again.policy == Policy() and again.state == "partial"
    assert "- Adjudication: partial (" in render(run, again)


def test_judging_everything_leaves_no_pass_unjudged_and_no_bound(run, tmp_path):
    _, applied = complete_under(run, EVERYTHING, tmp_path)
    assert applied.state == "complete" and applied.policy.name == "all"
    assert not applied.sampled() and sum(applied.unjudged.values()) == 0
    text = render(run, applied)
    assert "lower bound" not in text and "the samples found" not in text
    assert ("the all policy calls for every answer the scorer did not mark correct, every "
            "flagged pass of B, every flagged pass of A and C and every unflagged pass") in text


def test_no_bound_where_no_pass_is_left_unjudged_or_nothing_is_sampled(run, tmp_path):
    _, applied = complete_under(run, Policy(flagged_ac=10_000, unflagged=10_000), tmp_path)
    assert applied.state == "complete" and applied.sampled() == ["flagged_ac", "unflagged"]
    text = render(run, applied)
    assert "lower bound" not in text and "the samples found" not in text
    everything = export([("run.json", run)], policy=EVERYTHING, verdicts=None, now=NOW)
    half = every_verdict(everything)[: len(everything["items"]) // 2]
    import_verdicts(submission(everything, half), everything, tmp_path / "half")
    partial = adjudicated(run, lines_of(tmp_path / "half", everything))
    assert partial.state == "partial" and sum(partial.unjudged.values()) > 0
    assert "no sampled pass judged yet" not in render(run, partial)


def test_verdicts_outside_the_called_groups_apply_but_no_estimate_reads_them(run, tmp_path):
    queue, _ = complete_under(run, EVERYTHING, tmp_path)
    lines = [{**line, "policy": queue["policy"] | {"name": "default", "strata": {
        "failure": "all", "flagged_b": "all", "flagged_ac": 20, "unflagged": 20}}}
             for line in lines_of(tmp_path, queue)]
    applied = adjudicated(run, lines)
    drawn = select(run)
    called = {c.key for g in drawn.queued() for c in g.copies}
    assert applied.state == "complete" and applied.other == len(run["records"]) - len(called)
    assert {record_key(r) for r in applied.judged_passes["unflagged"]} == {
        c.key for g in drawn.queued() if g.stratum == "unflagged" for c in g.copies}
    assert (f"{applied.other} more answer(s) hold a verdict outside the groups the policy "
            "calls for") in render(run, applied)


def test_the_policy_is_rebuilt_from_the_seed_most_lines_carry(run, queue, tmp_path):
    judged(run, queue, tmp_path, every_verdict(queue))
    lines = lines_of(tmp_path, queue)
    other = {"name": "custom", "seed": 7, "strata": {**queue["policy"]["strata"],
                                                       "unflagged": "all"}}
    mixed = [{**line, "policy": other} for line in lines[:2]] + lines[2:]
    assert adjudicated(run, mixed).policy == Policy()
    most = [{**line, "policy": other} for line in lines[:-2]] + lines[-2:]
    assert adjudicated(run, most).policy == Policy(unflagged=None, seed=7)
    wider = {"name": "custom", "seed": 2911, "strata": {**queue["policy"]["strata"],
                                                         "unflagged": "all"}}
    one = [{**lines[0], "policy": wider}, *lines[1:]]  # all beats any size of the same seed
    assert adjudicated(run, one).policy == Policy(unflagged=None)
    bare = [{k: v for k, v in line.items() if k != "policy"} for line in lines]
    assert adjudicated(run, bare).policy == Policy()


def test_a_verdict_whose_answer_changed_is_ignored_with_a_warning(run, queue, tmp_path,
                                                                  by_id):
    item = next(i for i in queue["items"] if i["family"] == "AC" and i["stratum"] == "failure"
                and i["answerable"])
    import_verdicts(submission(queue, [{"id": item["id"], "outcome": "correct"}]), queue,
                    tmp_path)
    copy0 = item["copies"][0]
    key = (copy0["view"], item["item_id"], copy0["repeat"])
    original = next(r for r in run["records"] if record_key(r) == key)
    changed = rescored(run, by_id, key, answer=original["answer"] + " Thanks.")
    applied = adjudicated(changed, lines_of(tmp_path, queue))
    assert applied.stale == 1 and key not in applied.used
    record = next(r for r in applied.records if record_key(r) == key)
    assert record["score"]["outcome"] == next(
        r for r in changed["records"] if record_key(r) == key)["score"]["outcome"]
    assert "1 whose answer no longer matches the file" in render(changed, applied)


def test_a_line_for_another_answer_or_outcome_is_ignored(run, queue, tmp_path):
    item = answerable_item(queue)
    import_verdicts(submission(queue, [{"id": item["id"], "outcome": "correct"}]), queue,
                    tmp_path)
    lines = lines_of(tmp_path, queue)
    foreign = {**lines[0], "repeat": 9}
    elsewhere = {**lines[0], "run_id": "20260101T000000-mock-other"}
    impossible = {**lines[0], "outcome": "answered"}
    applied = adjudicated(run, [foreign, elsewhere, impossible])
    assert (applied.unknown, applied.invalid, applied.state) == (2, 1, "none")
    text = render(run, applied)
    assert "3 verdict line(s) ignored" in text and "holds no verdict that applies" in text
    twice = adjudicated(run, [lines[0], {**lines[0], "outcome": "wrong_number"}])
    assert twice.duplicate == 1 and twice.used[record_key_of(lines[0])]["outcome"] == (
        "wrong_number")
    assert "1 repeating an answer an earlier line decided" in render(run, twice)


def record_key_of(line):
    return line["view"], line["item_id"], line["repeat"]


def test_an_adjudicated_record_reads_as_its_verdict_in_every_rate_the_tables_read(run):
    """Every rate the adjudicated rows and differences read (the five outcomes) reads the
    verdict, from every automatic outcome to every verdict; correct on an unanswerable
    question too. The breakdown's parts of a wrong number (unsupported, contradiction) and the
    abstention flag are not read from adjudicated records: a verdict does not say which part."""
    read = {rate for rate, _ in (*ADJUDICATED_RATES, *COMPARED_RATES)}
    assert read == set(OUTCOMES)
    samples = {}
    for record in run["records"]:
        samples.setdefault((record["answerable"], record["score"]["outcome"]), record)
    assert {outcome for _, outcome in samples} == set(OUTCOMES)
    for (answerable, _), record in samples.items():
        for verdict in allowed_outcomes(answerable):
            moved = with_outcome(record, verdict)
            assert moved["score"]["outcome"] == verdict
            for rate in read:
                assert RATES[rate](moved) is (verdict == rate), (record["score"]["outcome"],
                                                                 verdict, rate)
            assert RATES["correct_unanswerable"](moved) == (
                None if answerable else verdict == "correct")
            assert moved["score"]["wrong_number"] is (verdict == "wrong_number")


def complete(results, tmp_path, outcome="correct"):
    queue = export([("run.json", results)], verdicts=None, now=NOW)
    import_verdicts(submission(queue, every_verdict(queue, outcome)), queue, tmp_path)
    return adjudicated(results, read_lines(verdict_path(tmp_path, run_id(results["meta"]))))


def test_the_comparison_uses_adjudicated_rates_only_when_every_run_is_complete(run, tmp_path):
    other = other_run(run)
    full, also = complete(run, tmp_path), complete(other, tmp_path)
    assert (full.state, also.state) == ("complete", "complete")
    named = [("one.json", run), ("two.json", other)]
    both = render_comparison(named, [full, also])
    assert ("**adjudicated**: every run's adjudication is complete (policy: default in runs "
            "1 and 2 (") in both
    assert "Passes nobody judged keep their automatic outcome" in both
    correct_a = next(line for line in both.splitlines()
                     if line.startswith("| A  baseline agent | Correct |"))
    assert correct_a.count("100.0%") == 2
    first = queue_of(run)["items"][0]
    halfway = adjudicated(other, [line for line in read_lines(verdict_path(
        tmp_path, run_id(other["meta"]))) if line["queue_item"] != first["id"].replace(
            run_id(run["meta"]), run_id(other["meta"]))])
    assert halfway.state == "partial"
    mixed = render_comparison(named, [full, halfway])
    assert "**automatic**" in mixed and "complete in run 1" in mixed
    assert "partial in run 2" in mixed
    assert re.search(r"\| complete under the default policy \|\n"
                     r".*\| partial \(\d+ of \d+\) under the default policy \|", mixed)
    automatic = render_comparison(named, [full, adjudicated(other, None)])
    assert "none in run 2" in automatic
    assert next(line for line in automatic.splitlines()
                if line.startswith("| A  baseline agent | Correct |")).count("100.0%") < 2


def queue_of(results):
    return export([("run.json", results)], verdicts=None, now=NOW)


# ---------------------------------------------------------------- the commands


def test_export_and_import_from_the_command_line(run, tmp_path, capsys):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(run), encoding="utf-8")
    out = tmp_path / "queue.json"
    verdicts = tmp_path / "verdicts"
    assert main(["export", str(source), "--out", str(out), "--dir", str(verdicts)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert "decisions" in capsys.readouterr().out
    sent = tmp_path / "sent.json"
    first = written["items"][0]
    sent.write_text(json.dumps(submission(written, [{"id": first["id"], "outcome": "correct"}])),
                    encoding="utf-8")
    assert main(["import", str(sent), "--queue", str(out), "--dir", str(verdicts)]) == 0
    assert len(read_lines(verdict_path(verdicts, written["runs"][0]["run_id"]))) == len(
        first["copies"])
    sent.write_text(json.dumps(submission(written, [{"id": first["id"],
                                                     "outcome": "wrong_number"}])),
                    encoding="utf-8")
    assert main(["import", str(sent), "--queue", str(out), "--dir", str(verdicts)]) == 1
    assert "--replace" in capsys.readouterr().err
    old = copy.deepcopy(run)
    old["meta"]["scorer_version"] = "1"
    source.write_text(json.dumps(old), encoding="utf-8")
    assert main(["export", str(source), "--out", str(tmp_path / "no.json")]) == 1
    assert "bench.rescore" in capsys.readouterr().err
    assert not (tmp_path / "no.json").exists()


def test_the_command_line_sets_the_policy(run, tmp_path, capsys):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(run), encoding="utf-8")
    out = tmp_path / "queue.json"

    def policy(*flags):
        assert main(["export", str(source), "--out", str(out), "--dir", str(tmp_path / "v"),
                     *flags]) == 0
        return json.loads(out.read_text(encoding="utf-8"))["policy"]

    assert policy()["strata"] == {"failure": "all", "flagged_b": "all", "flagged_ac": 20,
                                  "unflagged": 20}
    custom = policy("--flagged-ac", "3", "--unflagged", "all", "--seed", "4")
    assert (custom["name"], custom["seed"], custom["strata"]["flagged_ac"],
            custom["strata"]["unflagged"]) == ("custom", 4, 3, "all")
    assert set(policy("--all")["strata"].values()) == {"all"}
    assert "policy all (seed 2911)" in capsys.readouterr().out
    for flags in (["--all", "--unflagged", "3"], ["--flagged-ac", "x"], ["--unflagged", "-1"]):
        with pytest.raises(SystemExit):
            main(["export", str(source), "--out", str(out), *flags])
