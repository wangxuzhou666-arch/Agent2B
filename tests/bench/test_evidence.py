"""Stored evidence: every record carries what it was scored from (or points to the record that
does), scoring a record again from it gives back the stored score exactly, and it holds the
same numbers the run read in memory. Every run here is a dry run."""

import json

import pytest
from bench.evidence import (
    baseline_evidence,
    digest,
    evidence_of,
    record_key,
    resolve,
    stored,
    twotrack_evidence,
    view_of,
)
from bench.questions import build_questions
from bench.run import RunConfig, run_benchmark
from bench.score import SCORER_VERSION, Pool, result_numbers, score
from bench.world import build_world


@pytest.fixture(scope="module")
def items():
    world = build_world()
    try:
        return {item.id: item for item in build_questions(world)}
    finally:
        world.close()


@pytest.fixture(scope="module")
def captured():
    """A dry run of every system (a quarter of the baseline's answers carry an injected
    number), with each BaselineRun and twotrack response the run held in memory."""
    runs: dict[str, list] = {"baseline": [], "twotrack": []}
    with pytest.MonkeyPatch.context() as patch:
        import bench.run as run_module

        run_baseline, run_twotrack = run_module.run_baseline, run_module.run_twotrack

        def baseline(*args, **kwargs):
            runs["baseline"].append(run_baseline(*args, **kwargs))
            return runs["baseline"][-1]

        def twotrack(*args, **kwargs):
            runs["twotrack"].append(run_twotrack(*args, **kwargs))
            return runs["twotrack"][-1]

        patch.setattr(run_module, "run_baseline", baseline)
        patch.setattr(run_module, "run_twotrack", twotrack)
        results = run_benchmark(RunConfig(limit=30))
    # as a result file holds it
    return json.loads(json.dumps(results, ensure_ascii=False)), runs


def test_full_evidence_on_A_and_B_seen_and_pointers_on_C_and_B_text(captured):
    results, _ = captured
    assert results["meta"]["scorer_version"] == SCORER_VERSION
    for record in results["records"]:
        evidence = record["evidence"]
        if record["view"] == "A":
            assert evidence["system"] == "baseline" and set(evidence) == {"system", "calls"}
            assert all(set(call) == {"tool", "status", "payload"} for call in evidence["calls"])
        elif record["view"] == "B_seen":
            assert evidence["system"] == "twotrack" and set(evidence) == {"system", "tool",
                                                                          "result"}
            if evidence["result"] is not None:
                assert set(evidence["result"]) == {"rows", "aggregates", "row_count"}
        else:
            assert evidence == {"shared_with": {"C": "A", "B_text": "B_seen"}[record["view"]]}


def test_a_pointer_resolves_to_the_evidence_of_the_same_question_run(captured):
    results, _ = captured
    by_key = {record_key(r): r for r in results["records"]}
    for record in results["records"]:
        if "shared_with" in record["evidence"]:
            other = by_key[(record["evidence"]["shared_with"], record["item_id"],
                            record["repeat"])]
            assert resolve(record, by_key) == other["evidence"]
    # a file written before evidence was stored has none to resolve
    assert resolve({"view": "A", "item_id": "x", "repeat": 0}, {}) is None


def test_scoring_again_from_the_stored_evidence_gives_the_stored_score(captured, items):
    results, _ = captured
    by_key = {record_key(r): r for r in results["records"]}
    for record in results["records"]:
        evidence = resolve(record, by_key)
        view = view_of(record["view"], record["answer"], evidence)
        again = score(items[record["item_id"]], view, evidence_of(evidence))
        assert again.model_dump(mode="json") == record["score"], record_key(record)


def test_the_detail_fingerprints_what_was_stored(captured):
    results, _ = captured
    for record in results["records"]:
        if record["view"] == "A":
            calls = record["detail"]["tool_calls"]
            assert len(calls) == len(record["evidence"]["calls"])
            for call, kept in zip(calls, record["evidence"]["calls"], strict=True):
                assert call["payload_digest"] == digest(kept["payload"])
                assert call["payload_chars"] == len(kept["payload"])
        elif record["view"] == "B_seen":
            assert record["detail"]["result_digest"] == digest(record["evidence"]["result"])


def test_stored_evidence_holds_the_numbers_the_run_read_in_memory(captured):
    """The JSON round trip changes no tool output: each pool built from the stored evidence
    equals the pool built from the results the run held."""
    _, runs = captured
    assert runs["baseline"] and runs["twotrack"]
    for run in runs["baseline"]:
        rebuilt = evidence_of(stored(baseline_evidence(run)))
        held = [(name, Pool(result_numbers(r.rows, r.aggregates, r.provenance.row_count)))
                for name, r in run.results]
        assert [(name, pool.values) for name, pool in rebuilt.outputs] == [
            (name, pool.values) for name, pool in held]
    for run in runs["twotrack"]:
        response = run.response
        rebuilt = evidence_of(stored(twotrack_evidence(response)))
        if response is None or not (response.provenance or response.rows
                                    or response.aggregates):
            assert rebuilt.outputs == []
            continue
        count = response.provenance.row_count if response.provenance else len(response.rows)
        held = Pool(result_numbers(response.rows, response.aggregates, count))
        assert [pool.values for _, pool in rebuilt.outputs] == [held.values]


def test_only_tool_results_become_outputs():
    """A call the model read that is no result (a problem, a confirmation request) adds its
    digits to the extra pool, never an output, as the in-memory run kept only results."""
    problem = {"tool": "po_status", "status": "ok",
               "payload": json.dumps({"status": "ok", "problem": "PO-99999 is not on file"})}
    result = {"tool": "po_status", "status": "ok", "payload": json.dumps(
        {"rows": [], "aggregates": {"po_count": 0}, "columns": [], "row_count": 0,
         "scope": "", "message": ""})}
    rebuilt = evidence_of({"system": "baseline", "calls": [problem, result]})
    assert [tool for tool, _ in rebuilt.outputs] == ["po_status"]
    assert rebuilt.empty and rebuilt.extra.values == [0.0, 99999.0]


def test_C_alone_keeps_its_own_evidence():
    results = run_benchmark(RunConfig(limit=3, systems=("C",)))
    for record in results["records"]:
        assert record["evidence"]["system"] == "baseline"
        assert "shared_with" not in record["tokens"]
