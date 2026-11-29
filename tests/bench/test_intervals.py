"""Intervals with the question as the unit: repeats are not independent samples, and B - A is
read on the same questions."""

import random

import pytest
from bench.report import render
from bench.run import RunConfig, run_benchmark
from bench.score import (
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    cluster_interval,
    paired_difference,
    rate_interval,
    wilson,
)

QUESTIONS = 85


def answers(view: str, correct_by_question: list[list[bool]]) -> list[dict]:
    """One record per question and repeat: ``correct_by_question[q][r]``. Only the fields the
    rates read; a wrong answer counts as a wrong number."""
    return [{"view": view, "item_id": f"q-{q:03d}", "repeat": r, "answerable": True,
             "score": {"correct": ok, "wrong_number": not ok, "abstained": False}}
            for q, repeats in enumerate(correct_by_question) for r, ok in enumerate(repeats)]


def identical(correct: int, repeats: int, view: str = "A") -> list[dict]:
    """``correct`` of the questions right in every repeat, the rest wrong in every repeat."""
    return answers(view, [[q < correct] * repeats for q in range(QUESTIONS)])


def width(interval: tuple[float, float]) -> float:
    return interval[1] - interval[0]


# ---------------------------------------------------------------- repeats are not samples


def test_identical_repeats_give_the_interval_of_one_repeat():
    one, three = identical(51, 1), identical(51, 3)
    # The unit is the question: tripling answers that agree adds nothing. Same seed and same
    # questions draw the same resamples, and each share is the same fraction, so the bootstrap
    # intervals agree to rounding (1e-12).
    assert cluster_interval(three, "correct") == pytest.approx(
        cluster_interval(one, "correct"), abs=1e-12)
    # What the report prints for three repeats, against what it prints for one (Wilson on 85):
    # within 15%. Over 200 seeds the ratio of the two widths stayed within 0.92 to 1.10 (the
    # bootstrap's Monte Carlo spread at 2,000 resamples plus its Wald-like shape), so 15% holds
    # for any seed and still fails a method that counts every answer.
    reported = rate_interval(three, "correct")
    assert width(reported) == pytest.approx(width(wilson(51, QUESTIONS)), rel=0.15)
    # The old way, every answer an independent sample: about 1/sqrt(3) of that width.
    assert width(wilson(153, 3 * QUESTIONS)) < 0.75 * width(reported)


def test_a_rate_every_answer_agrees_on_gets_wilson_on_the_questions():
    # a zero-width bootstrap interval would claim the rate is known exactly
    assert rate_interval(identical(0, 3), "correct") == wilson(0, QUESTIONS)
    assert rate_interval(identical(QUESTIONS, 3), "correct") == wilson(QUESTIONS, QUESTIONS)
    assert cluster_interval(identical(0, 3), "correct") == (0.0, 0.0)


def test_repeats_that_vary_inside_a_question_do_narrow_the_interval():
    rng = random.Random(5)
    varying = answers("A", [[rng.random() < 0.6 for _ in range(3)] for _ in range(QUESTIONS)])
    agreeing = identical(51, 3)
    assert width(rate_interval(varying, "correct")) < 0.8 * width(
        rate_interval(agreeing, "correct"))


def test_one_repeat_keeps_the_wilson_interval():
    assert rate_interval(identical(51, 1), "correct") == wilson(51, QUESTIONS)


def test_intervals_do_not_depend_on_the_order_of_the_records():
    rng = random.Random(9)
    records = answers("A", [[rng.random() < 0.5 for _ in range(3)] for _ in range(40)])
    shuffled = records[:]
    random.Random(1).shuffle(shuffled)
    assert rate_interval(records, "correct") == rate_interval(shuffled, "correct")
    assert rate_interval(records, "correct") == rate_interval(records, "correct")


# ---------------------------------------------------------------- paired differences


def _patterns(seed: int, questions: int = 40) -> list[list[bool]]:
    rng = random.Random(seed)
    return [[rng.random() < 0.5 for _ in range(3)] for _ in range(questions)]


def test_b_never_worse_than_a_on_any_question_has_a_lower_bound_of_at_least_zero():
    a = _patterns(11)
    # B: A's answers, plus a fixed share of A's misses turned right
    b = [[ok or (q + r) % 3 == 0 for r, ok in enumerate(repeats)] for q, repeats in enumerate(a)]
    correct = paired_difference(answers("B_seen", b), answers("A", a), "correct")
    assert correct.estimate > 0 and correct.low >= 0
    wrong = paired_difference(answers("B_seen", b), answers("A", a), "wrong_number")
    assert wrong.estimate < 0 and wrong.high <= 0
    assert correct.questions == 40


def test_no_difference_has_an_interval_that_holds_zero():
    a = _patterns(12)
    same = paired_difference(answers("B_seen", a), answers("A", a), "correct")
    assert same.estimate == 0 and same.low <= 0 <= same.high
    # B wins on as many questions as it loses, by as much: the estimate is 0, the interval is
    # not a point
    b = [list(repeats) for repeats in a]
    for q in range(0, 20, 2):
        b[q], b[q + 1] = [True] * 3, [False] * 3
    a_swapped = [list(repeats) for repeats in a]
    for q in range(0, 20, 2):
        a_swapped[q], a_swapped[q + 1] = [False] * 3, [True] * 3
    balanced = paired_difference(answers("B_seen", b), answers("A", a_swapped), "correct")
    assert balanced.estimate == pytest.approx(0) and balanced.low < 0 < balanced.high


def test_differences_use_only_the_questions_both_answered():
    a = answers("A", [[True], [False], [True]])
    b = [r for r in answers("B_seen", [[True], [True], [True]]) if r["item_id"] != "q-002"]
    gap = paired_difference(b, a, "correct")
    assert gap.questions == 2 and gap.estimate == pytest.approx(0.5)


# ---------------------------------------------------------------- the report


@pytest.fixture(scope="module")
def repeated_run():
    return run_benchmark(RunConfig(limit=12, repeats=2))


def test_the_same_records_give_the_same_report(repeated_run):
    assert render(repeated_run) == render(repeated_run)


def test_the_report_says_how_its_intervals_were_computed(repeated_run):
    text = render(repeated_run)
    assert "cluster bootstrap" in text and "unit of analysis" in text
    assert f"{BOOTSTRAP_RESAMPLES:,} resamples" in text and f"seed {BOOTSTRAP_SEED}" in text
    assert "## Differences against A (same questions)" in text and "| B seen − A | 12 |" in text
    assert "Small samples:" in text and "too small to draw conclusions from" in text
    single = run_benchmark(RunConfig(limit=12))
    assert "Brackets are 95% Wilson intervals" in render(single)
