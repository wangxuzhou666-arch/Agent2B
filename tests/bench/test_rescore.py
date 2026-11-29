"""Re-scoring a result file offline: from the evidence it stores (checked against its digests),
or, for a file written before evidence was stored, from evidence rebuilt by replay and trusted
only when it reproduces what the file records. Every run here is a dry run."""

import copy
import json
import re

import pytest
from bench.evidence import evidence_of, record_key, resolve, view_of
from bench.questions import build_questions, question_numbers
from bench.report import render, render_comparison
from bench.rescore import Refused, main, rescore, v1_reading
from bench.run import RunConfig, run_benchmark
from bench.score import SCORER_VERSION, Evidence, Pool, View, numbers_in, score
from bench.world import build_world

from bench import rescore as rescore_module
from twotrack.core.narration import format_number

NOW = "2026-11-29T00:00:00+00:00"


@pytest.fixture(scope="module")
def items():
    world = build_world()
    try:
        return {item.id: item for item in build_questions(world)}
    finally:
        world.close()


@pytest.fixture(scope="module")
def native():
    """A dry run of every system over every question, as its result file holds it."""
    return json.loads(json.dumps(run_benchmark(RunConfig()), ensure_ascii=False))


def stripped(results, *, digests=True):
    """``results`` as a file from before evidence was stored: no evidence, and (``digests``)
    none of the digests a run now records."""
    old = copy.deepcopy(results)
    for record in old["records"]:
        del record["evidence"]
        if digests:
            record["detail"].pop("result_digest", None)
            for call in record["detail"].get("tool_calls") or []:
                del call["payload_digest"]
    return old


@pytest.fixture(scope="module")
def v1_file(native, items):
    """``native`` as scorer v1 would have written it: no evidence, no digests, no scorer
    version, and each score's numbers, expected numbers and names found as v1 read them."""
    old = stripped(native)
    del old["meta"]["scorer_version"]
    by_key = {record_key(r): r for r in native["records"]}
    for record in old["records"]:
        evidence = resolve(by_key[record_key(record)], by_key)
        reading = v1_reading(items[record["item_id"]],
                             view_of(record["view"], record["answer"], evidence),
                             evidence_of(evidence))
        record["score"].update(reading)
    return old


def find(results, view, test=lambda r: True):
    return next(r for r in results["records"] if r["view"] == view and test(r))


def ok_call(record):
    return any(c["status"] == "ok" for c in record["detail"]["tool_calls"])


def has_result(record):
    return record["detail"].get("scope") is not None and bool(record["detail"]["aggregates"])


def refused(results):
    with pytest.raises(Refused) as caught:
        rescore(results, now=NOW)
    return "\n".join(caught.value.problems)


def shifted(text):
    """Every digit 1-8 one up: the same length, still valid JSON, every number different."""
    return re.sub(r"[1-8]", lambda m: str(int(m.group()) + 1), text)


# ---------------------------------------------------------------- stored evidence


def test_stored_evidence_rescores_to_the_same_scores(native):
    before = json.dumps(native, sort_keys=True)
    out = rescore(native, now=NOW)
    assert json.dumps(native, sort_keys=True) == before  # the input is left as it was
    assert [r["score"] for r in out["records"]] == [r["score"] for r in native["records"]]
    meta = out["meta"]
    assert meta["scorer_version"] == SCORER_VERSION
    assert meta["rescored"]["at"] == NOW
    assert meta["rescored"]["from_version"] == SCORER_VERSION
    assert meta["rescored"]["evidence"] == "stored"
    assert meta["rescored"]["outcomes_changed"] == 0
    assert meta["rescored"]["git"]["commit"]
    for view, block in native["summary"].items():
        for key in ("outcomes", "cost_usd", "prompt_tokens", "completion_tokens", "n"):
            assert out["summary"][view][key] == block[key], (view, key)


def test_a_tampered_payload_is_refused(native):
    tampered = copy.deepcopy(native)
    call = find(tampered, "A", ok_call)["evidence"]["calls"][0]
    call["payload"] = shifted(call["payload"])
    assert "payload digest" in refused(tampered)


def test_a_tampered_payload_digest_is_refused(native):
    tampered = copy.deepcopy(native)
    find(tampered, "A", ok_call)["detail"]["tool_calls"][0]["payload_digest"] = "0" * 16
    assert "payload digest" in refused(tampered)


def test_a_tampered_result_is_refused(native):
    tampered = copy.deepcopy(native)
    result = find(tampered, "B_seen", has_result)["evidence"]["result"]
    name = next(iter(result["aggregates"]))
    result["aggregates"][name] = 123456.5
    problems = refused(tampered)
    assert "result digest" in problems and "aggregates differ" in problems


def test_a_tampered_result_digest_is_refused(native):
    tampered = copy.deepcopy(native)
    find(tampered, "B_seen", has_result)["detail"]["result_digest"] = "0" * 16
    assert "result digest" in refused(tampered)


def test_stored_evidence_without_its_digests_is_refused(native):
    tampered = copy.deepcopy(native)
    del find(tampered, "A", ok_call)["detail"]["tool_calls"][0]["payload_digest"]
    del find(tampered, "B_seen", has_result)["detail"]["result_digest"]
    problems = refused(tampered)
    assert "holds no payload digest" in problems and "holds no result digest" in problems


def test_a_call_the_record_does_not_list_is_refused(native):
    tampered = copy.deepcopy(native)
    record = find(tampered, "A", ok_call)
    calls = record["evidence"]["calls"]
    calls.append(dict(calls[0]))
    assert "tool calls" in refused(tampered)
    calls.pop()
    calls[0]["tool"] = "another_tool"
    assert "tool another_tool" in refused(tampered)


def test_a_score_its_own_version_does_not_give_back_is_refused(native):
    tampered = copy.deepcopy(native)
    record = find(tampered, "A", lambda r: r["score"]["outcome"] == "correct")
    record["score"]["outcome"] = "wrong_number"
    assert "from the same version" in refused(tampered)


def test_a_pointer_to_evidence_the_file_does_not_hold_is_refused(native):
    tampered = copy.deepcopy(native)
    find(tampered, "C")["evidence"] = {"shared_with": "Z"}
    assert "points to Z" in refused(tampered)


def test_evidence_on_some_records_only_is_refused(native):
    tampered = copy.deepcopy(native)
    del find(tampered, "B_text")["evidence"]
    assert f"1 of {len(tampered['records'])} records carry no evidence" in refused(tampered)


# ---------------------------------------------------------------- what the file was measured on


def test_a_foreign_question_set_is_refused(native):
    foreign = copy.deepcopy(native)
    foreign["meta"]["question_set"]["digest"] = "0" * 16
    assert f"question-set digest differs: the file has {'0' * 16}" in refused(foreign)


def test_a_question_the_set_does_not_have_is_refused(native):
    foreign = copy.deepcopy(native)
    find(foreign, "A")["item_id"] = "zz-99"
    assert "questions not in the current set: zz-99" in refused(foreign)


def test_other_data_is_refused(native):
    other = copy.deepcopy(native)
    other["meta"]["data"]["digests"]["baseline"][0]["after"] = "f" * 16
    assert "data digest differs" in refused(other)
    other = copy.deepcopy(native)
    other["meta"]["data"]["rng_seed"] += 1
    assert "data rng_seed differs" in refused(other)
    other["meta"]["data"]["digests"] = {}
    assert "no data digest" in refused(other)


# ---------------------------------------------------------------- replay


def test_an_old_file_is_replayed_and_matches_the_native_run(native):
    out = rescore(stripped(native), now=NOW)
    assert out["meta"]["rescored"]["evidence"] == "replayed"
    natives = {record_key(r): r for r in native["records"]}
    replayed = {record_key(r): r for r in out["records"]}
    for key, record in natives.items():
        assert resolve(replayed[key], replayed) == resolve(record, natives), key
        assert replayed[key]["evidence"] == record["evidence"], key
        assert replayed[key]["detail"] == record["detail"], key  # the digests written back
        assert replayed[key]["score"] == record["score"], key
    # the output holds its evidence: it re-scores from it as a stored file
    again = rescore(out, now=NOW)
    assert again["meta"]["rescored"]["evidence"] == "stored"
    assert again["meta"]["rescored"]["previous"]["evidence"] == "replayed"
    assert [r["score"] for r in again["records"]] == [r["score"] for r in out["records"]]


def test_a_v1_file_is_replayed_and_checked_under_the_v1_rules(native, v1_file):
    out = rescore(v1_file, now=NOW)
    assert out["meta"]["rescored"]["from_version"] == "1"
    assert out["meta"]["scorer_version"] == SCORER_VERSION
    assert [r["score"] for r in out["records"]] == [r["score"] for r in native["records"]]


def test_corrupting_one_replayed_payload_fails_the_fidelity_check(native, v1_file,
                                                                  monkeypatch):
    # the first A record whose answer has a number its payload states, and its first result
    target = find(native, "A", lambda r: ok_call(r) and any(
        n["role"] == "expected" for n in r["score"]["numbers"]))
    before = [r for r in native["records"] if r["view"] == "A"]
    index = sum(len(r["detail"]["tool_calls"]) for r in before[:before.index(target)])
    index += next(i for i, c in enumerate(target["detail"]["tool_calls"]) if c["status"] == "ok")
    real, seen = rescore_module.execute_call, []

    def corrupt(world, name, raw):
        call, payload, result = real(world, name, raw)
        seen.append(name)
        return call, shifted(payload) if len(seen) == index + 1 else payload, result

    monkeypatch.setattr(rescore_module, "execute_call", corrupt)
    where = f"{target['item_id']} r{target['repeat']}"
    for old in (stripped(native), v1_file):
        seen.clear()
        assert f"C {where}: the lock over A's answer" in refused(old)


def test_corrupting_one_replayed_result_fails_the_fidelity_check(native, v1_file,
                                                                 monkeypatch):
    target = find(native, "B_seen", has_result)
    real = rescore_module._twotrack_replay

    def corrupt(world, record):
        evidence, scope = real(world, record)
        if record_key(record) == record_key(target):
            evidence["result"]["rows"] = evidence["result"]["rows"][1:]
        return evidence, scope

    monkeypatch.setattr(rescore_module, "_twotrack_replay", corrupt)
    where = f"B_seen {target['item_id']} r{target['repeat']}"
    for old in (stripped(native), v1_file):
        assert f"{where}: rows" in refused(old)


@pytest.mark.parametrize(("view", "test", "edit", "problem"), [
    ("A", ok_call, lambda r: r["detail"]["tool_calls"][0].update(status="error"), "status ok"),
    ("A", ok_call, lambda r: r["detail"]["tool_calls"][0].update(
        payload_chars=r["detail"]["tool_calls"][0]["payload_chars"] + 1),
     "payload characters"),
    ("C", lambda r: True, lambda r: r["detail"].update(
        allowed_numbers=r["detail"]["allowed_numbers"] + 1), "numbers the lock allows"),
    ("C", lambda r: True, lambda r: r["detail"].update(stripped=r["detail"]["stripped"] + 1),
     "numbers the lock strips"),
    ("C", lambda r: True, lambda r: r.update(answer=r["answer"] + " Done."),
     "leaves a different answer"),
    ("B_seen", has_result, lambda r: r["detail"].update(scope=None),
     "a result ran, the record shows none"),
    ("B_seen", lambda r: r["detail"].get("scope") is None,
     lambda r: r["detail"].update(scope="all SKUs"), "no result ran, the record shows one"),
    ("B_seen", has_result, lambda r: r["detail"].update(scope="elsewhere"), "data scope"),
    ("B_seen", has_result, lambda r: r["detail"]["aggregates"].update(
        {k: 0.125 for k in r["detail"]["aggregates"]}), "aggregates differ"),
    ("B_seen", has_result, lambda r: r["detail"].update(
        rows_shown=r["detail"]["rows_shown"] + 1), "rows"),
])
def test_a_replay_that_differs_from_the_record_is_refused(native, view, test, edit, problem):
    old = stripped(native)
    edit(find(old, view, test))
    assert problem in refused(old)


def test_a_replay_is_checked_against_any_digest_the_file_holds(native):
    old = stripped(native, digests=False)
    assert rescore(old, now=NOW)["meta"]["rescored"]["evidence"] == "replayed"
    find(old, "A", ok_call)["detail"]["tool_calls"][0]["payload_digest"] = "0" * 16
    find(old, "B_seen", has_result)["detail"]["result_digest"] = "0" * 16
    problems = refused(old)
    assert "payload digest" in problems and "result digest" in problems


def _digit_reading(scored):
    return {"numbers": [{k: n[k] for k in ("text", "source", "role", "distractor_of")}
                        for n in scored["numbers"] if n["form"] == "digits"],
            "expected_found": scored["expected_found"], "text_found": scored["text_found"]}


def test_the_v1_reading_agrees_with_the_scorer_where_v2_changed_nothing(native, items):
    """v2 changed no rule that reads a number written in digits against the evidence, so on
    every record (its own answer, and an answer made of the item's expected values, their
    stand-ins, the question's numbers and one invented number) the v1 reading equals the
    current scorer's reading of its digits. A later version that changes such a rule lists
    here the records it changes."""
    by_key = {record_key(r): r for r in native["records"]}
    roles = set()
    for record in native["records"]:
        evidence, item = resolve(record, by_key), items[record["item_id"]]
        values = [*(e.value for e in item.expected),
                  *(d for e in item.expected for d in e.distractors or []),
                  *question_numbers(item.text), *(n.value for n in numbers_in(item.text)),
                  777.77]
        for answer in (record["answer"], "; ".join(format_number(v) for v in values)):
            view = view_of(record["view"], answer, evidence)
            reading = v1_reading(item, view, evidence_of(evidence))
            assert reading == _digit_reading(score(item, view, evidence_of(evidence))
                                             .model_dump(mode="json")), record_key(record)
            roles |= {(n["role"], n["distractor_of"] is not None) for n in reading["numbers"]}
    assert roles >= {("expected", False), ("echo", False), ("supported", False),
                     ("unsupported", False), ("supported", True), ("unsupported", True)}


def test_the_v1_reading_does_not_credit_a_coincidence(items):
    """An expected value that only a tool measuring something else backs is not expected."""
    coincidences = 0
    for item in items.values():
        answer = "; ".join(format_number(e.value) for e in item.expected)
        evidence = Evidence([("unrelated_tool", Pool([e.value for e in item.expected]))])
        view = View(text=answer)
        reading = v1_reading(item, view, evidence)
        assert reading == _digit_reading(score(item, view, evidence).model_dump(mode="json"))
        coincidences += sum(n["role"] == "supported" for n in reading["numbers"])
    assert coincidences

def test_a_v1_role_the_evidence_does_not_give_is_refused(v1_file):
    old = copy.deepcopy(v1_file)
    record = find(old, "B_seen", lambda r: any(n["role"] == "supported"
                                               for n in r["score"]["numbers"]))
    number = next(n for n in record["score"]["numbers"] if n["role"] == "supported")
    number["role"] = "unsupported"
    assert f"under scorer v1 '{number['text']}' was unsupported, the evidence makes it " \
           "supported" in refused(old)


@pytest.mark.parametrize("field", ["expected_found", "text_found"])
def test_v1_findings_the_evidence_does_not_give_are_refused(v1_file, field):
    old = copy.deepcopy(v1_file)
    record = find(old, "B_seen", lambda r: bool(r["score"][field]))
    record["score"][field] = [not found for found in record["score"][field]]
    assert f"under scorer v1 {field} is" in refused(old)


def test_a_replay_with_no_rules_to_check_it_against_is_refused(native):
    old = stripped(native)
    old["meta"]["scorer_version"] = "7"
    assert "no rules of scorer v7" in refused(old)


def test_a_run_that_changed_its_data_is_not_replayed(native):
    old = stripped(native)
    old["meta"]["data"]["unchanged"] = False
    assert "changed its data" in refused(old)


def test_C_without_A_is_not_replayed(v1_file):
    old = copy.deepcopy(v1_file)
    old["records"] = [r for r in old["records"] if r["view"] != "A"]
    assert "C ran without A" in refused(old)


# ---------------------------------------------------------------- labels and the report


def test_a_dry_run_stays_labelled_one_whatever_its_provider_says(native):
    disguised = copy.deepcopy(native)
    disguised["meta"].update(provider="openai_compat", endpoint_host="api.example.com")
    out = rescore(disguised, now=NOW)
    assert out["meta"]["rescored"]["dry_run"] is True
    assert "DRY RUN" in render(out)


def test_the_report_says_the_file_was_re_scored_and_how(native, v1_file):
    out = rescore(v1_file, now=NOW)
    text = render(out)
    assert "scorer v2" in text
    assert f"- Re-scored {NOW} from scorer v1, from evidence rebuilt by replaying" in text
    assert "Re-scored" not in render(native)


def test_the_comparison_tells_a_replayed_file_from_a_recorded_one(native):
    replayed = rescore(stripped(native), now=NOW)
    text = render_comparison([("one.json", native), ("two.json", replayed)])
    assert ("evidence: evidence recorded in run 1 (`offline (run 1)`); evidence replayed in "
            "run 2 (`offline (run 2)`)") in text
    assert "| recorded |" in text and "| replayed |" in text
    again = rescore(replayed, now=NOW)  # a replay stays a replay through later re-scores
    text = render_comparison([("two.json", replayed), ("three.json", again)])
    assert "evidence:" not in text


def test_the_command_writes_next_to_the_input_and_never_over_it(native, tmp_path, capsys):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(native), encoding="utf-8")
    assert main([str(source)]) == 0
    written = json.loads((tmp_path / "run.rescored.json").read_text(encoding="utf-8"))
    assert written["meta"]["rescored"]["evidence"] == "stored"
    assert "re-scored" in capsys.readouterr().out
    assert main([str(source), "--out", str(source)]) == 2
    assert json.loads(source.read_text(encoding="utf-8")) == native


def test_the_command_refuses_and_writes_nothing(native, tmp_path, capsys):
    foreign = copy.deepcopy(native)
    foreign["meta"]["question_set"]["digest"] = "0" * 16
    source = tmp_path / "run.json"
    source.write_text(json.dumps(foreign), encoding="utf-8")
    assert main([str(source)]) == 1
    assert "question-set digest differs" in capsys.readouterr().err
    assert not (tmp_path / "run.rescored.json").exists()
