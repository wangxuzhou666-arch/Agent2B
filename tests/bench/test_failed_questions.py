"""The report's list of failed questions: which system, which question, how often and why."""

from bench.fake_llm import ScriptedLLM
from bench.report import failed_question_lines, render
from bench.run import RunConfig, run_benchmark
from bench.score import failed_questions

RIGHT = {"outcome": "correct", "correct": True, "unsupported": 0, "contradiction": False}
UNSUPPORTED = {"outcome": "wrong_number", "correct": False, "unsupported": 1,
               "contradiction": False}
CONTRADICTION = {"outcome": "wrong_number", "correct": False, "unsupported": 0,
                 "contradiction": True}
INCOMPLETE = {"outcome": "incomplete", "correct": False, "unsupported": 0,
              "contradiction": False}
ABSTAINED = {**INCOMPLETE, "outcome": "abstained"}
ANSWERED = {**INCOMPLETE, "outcome": "answered"}


def answer(view: str, question: str, repeat: int, score: dict, *, category: str = "lookup",
           **extra) -> dict:
    return {"view": view, "item_id": question, "repeat": repeat, "category": category,
            "score": score, **extra}


def three(view: str, question: str, scores: list[dict], **kwargs) -> list[dict]:
    return [answer(view, question, r, s, **kwargs) for r, s in enumerate(scores)]


FAILED_CALL = [{"call": "baseline", "error": "APITimeoutError", "http_status": None}]

KNOWN = [
    *three("A", "lk-01", [UNSUPPORTED, RIGHT, UNSUPPORTED]),
    answer("A", "ag-02", 0, CONTRADICTION, category="aggregation", model_errors=FAILED_CALL),
    answer("A", "ag-02", 1, RIGHT, category="aggregation"),
    answer("A", "ag-02", 2, {**UNSUPPORTED, "contradiction": True}, category="aggregation"),
    *three("A", "rk-03", [RIGHT] * 3, category="ranking"),
    *three("C", "lk-01", [RIGHT] * 3),
    *three("C", "ag-02", [RIGHT] * 3, category="aggregation"),
    *three("B_seen", "un-04", [RIGHT, ANSWERED, RIGHT], category="unanswerable"),
    *three("B_seen", "rk-03", [ABSTAINED, ABSTAINED, INCOMPLETE], category="ranking",
           error="ToolError"),
]


def test_known_failures_are_listed_with_their_counts_and_types():
    assert failed_questions(KNOWN) == [
        {"view": "A", "item_id": "lk-01", "category": "lookup", "answers": 3, "failed": 2,
         "types": {"unsupported": 2}},
        {"view": "A", "item_id": "ag-02", "category": "aggregation", "answers": 3, "failed": 2,
         "types": {"unsupported": 1, "contradiction": 2, "call_failed": 1}},
        {"view": "B_seen", "item_id": "un-04", "category": "unanswerable", "answers": 3,
         "failed": 1, "types": {"answered": 1}},
        {"view": "B_seen", "item_id": "rk-03", "category": "ranking", "answers": 3,
         "failed": 3, "types": {"abstained": 2, "incomplete": 1, "error": 3}},
    ]


def test_the_report_lists_them_and_names_the_systems_without_any():
    lines = failed_question_lines(KNOWN)
    assert "| A | `lk-01` | lookup | 2 of 3 | unsupported ×2 |" in lines
    assert ("| A | `ag-02` | aggregation | 2 of 3 | unsupported ×1, contradiction ×2, "
            "call failed ×1 |") in lines
    assert "| B seen | `un-04` | unanswerable | 1 of 3 | answered ×1 |" in lines
    assert ("| B seen | `rk-03` | ranking | 3 of 3 | abstained ×2, incomplete ×1, "
            "error ×3 |") in lines
    assert not any("`rk-03`" in line and line.startswith("| A |") for line in lines)
    assert lines[-1] == "No failed question: C  baseline + numeric lock."


def test_no_failures_says_so():
    clean = [*three("A", "lk-01", [RIGHT] * 3), *three("B_seen", "lk-01", [RIGHT] * 3)]
    assert failed_questions(clean) == []
    assert failed_question_lines(clean) == [
        "No failures: every system answered every question correctly in every repeat."]


def test_a_dry_run_lists_every_injected_wrong_number():
    fake = ScriptedLLM(hallucination_rate=1.0, mode="append", seed=1)
    results = run_benchmark(RunConfig(systems=("A", "C"), limit=15,
                                      client_factory=lambda system: fake))
    rows = [row for row in failed_questions(results["records"]) if row["view"] == "A"]
    assert {row["item_id"] for row in rows} == set(fake.injected)
    assert all(row["types"] == {"unsupported": 1} and row["failed"] == 1 for row in rows)
    text = render(results)
    assert "## Failed questions" in text
    assert f"| A | `{rows[0]['item_id']}` | {rows[0]['category']} | 1 of 1 | unsupported |" in text
