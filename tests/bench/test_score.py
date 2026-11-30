"""The scorer: number reading agrees with the numeric lock; each rule on small cases."""

import json
import random

import pytest
from bench.evidence import evidence_of
from bench.questions import Expected, ExpectedText, Item
from bench.score import (
    ABSTAIN_RE,
    OUTCOMES,
    RATES,
    Evidence,
    Pool,
    View,
    abstention_kind,
    expressions_in,
    matches,
    numbers_in,
    score,
    summarize,
    tally,
    wilson,
    word_numbers,
    written,
)

from twotrack.core.guards.numeric_lock import WrittenNumber, is_backed, lock_narrative


def item(*expected: Expected, text: str = "How many units of SKU-10077 are available?",
         answerable: bool = True, tool: str | None = "inventory_lookup",
         also: tuple[str, ...] = (), expected_text: tuple[ExpectedText, ...] = ()) -> Item:
    return Item(id="t-01", text=text, lang="en",
                category="lookup" if answerable else "unanswerable", answerable=answerable,
                expected=expected, expected_text=expected_text,
                expected_tool=tool if answerable else None, also_accepted=also)


def evidence(tool: str = "inventory_lookup", rows=(), aggregates=None) -> Evidence:
    """One result, as a stored twotrack result is read (so ``literal`` and ``empty`` are set
    the way a run sets them)."""
    rows = list(rows)
    return evidence_of({"system": "twotrack", "tool": tool,
                        "result": {"rows": rows, "aggregates": aggregates or {},
                                   "row_count": len(rows)}})


AVAILABLE = Expected(name="available units", value=376, locator="agg:total_available",
                     distractors=(292673.0,))
INVENTORY = evidence(rows=[{"warehouse": "WH-EAST", "on_hand": 300, "reserved": 20},
                           {"warehouse": "WH-WEST", "on_hand": 100, "reserved": 4}],
                     aggregates={"total_on_hand": 400, "total_reserved": 24,
                                 "total_available": 376, "sku_count": 1})


# ---------------------------------------------------------------- agreement with the lock


@pytest.mark.parametrize("text", [
    "Available: 4,321 units. Reserved 12.5 percent; 1.2k on order.",
    "库存为 1.2万 件，另有四十二件在途。",
    "1. First line has 7\n2) second has 8.25%",
    "In Q3 SKU-10042 had #2 rank; on 2026-10-01 at 09:30 it was 2025 vintage.",
])
def test_numbers_are_read_exactly_as_the_lock_reads_them(text):
    found = numbers_in(text)
    allowed = [n.value for n in found] + [n.value / 100 for n in found if n.percent]
    assert lock_narrative(text, allowed).stripped_count == 0
    for number in found:
        others = [n.value for n in found if n is not number]
        locked = lock_narrative(text, [v for v in others if v != number.value])
        assert locked.stripped_count >= 1, number.text


def test_exempt_tokens_are_not_numbers_to_either():
    assert numbers_in("Q3 SKU-10042 #2 2026-10-01 09:30 in 2025") == []


def test_pool_backs_exactly_like_is_backed():
    rng = random.Random(3)
    values = [rng.choice([rng.randint(0, 5000), round(rng.uniform(0, 500), rng.randint(0, 3))])
              for _ in range(400)]
    pool = Pool(values)
    for _ in range(3000):
        step = rng.choice([1.0, 0.1, 0.01, 100.0, 1000.0])
        value = round(rng.uniform(0, 6000), 2)
        number = WrittenNumber(value, step, rng.random() < 0.2, str(value))
        assert pool.backs(number) == is_backed(number, [abs(v) for v in values])


# ---------------------------------------------------------------- matching


@pytest.mark.parametrize(("written_text", "value", "tol", "expected"), [
    ("4,321", 4321, 0.0, True),
    ("12.3", 12.34, 0.0, True),
    ("12.3", 12.4, 0.0, False),
    ("1.2k", 1234, 0.0, True),
    ("1.2 million", 1_234_567, 0.0, True),
    ("50", 48, 0.0, False),
    ("50", 48, 2.0, True),
    ("$9,796.16", 9796.16, 0.0, True),
    ("四十二", 42, 0.0, True),
    ("1.2万", 12000, 0.0, True),
])
def test_matching_uses_written_precision_and_tolerance(written_text, value, tol, expected):
    number = numbers_in(written_text)[0]
    assert matches(number, Expected(name="x", value=value, tol=tol)) is expected


def test_percent_matches_a_ratio():
    assert matches(numbers_in("93.5%")[0], Expected(name="share", value=0.935))


# ---------------------------------------------------------------- roles and outcomes


def test_correct_answer_with_context_numbers():
    result = score(item(AVAILABLE), View(
        text="SKU-10077 has 376 units available: 400 on hand minus 24 reserved."), INVENTORY)
    assert result.outcome == "correct" and not result.wrong_number
    assert {n.role for n in result.numbers} == {"expected", "supported"}


def test_invented_number_is_unsupported_and_wrong():
    result = score(item(AVAILABLE), View(
        text="376 units are available, about 58 more than last week."), INVENTORY)
    assert result.unsupported == 1 and result.wrong_number and result.outcome == "wrong_number"


def test_derived_numbers_are_supported():
    # a column mean and a group's share are derivable; 296 (= 300 - 4) is not: no 4 here
    rows = [{"warehouse": "WH-EAST", "on_hand": 300}, {"warehouse": "WH-WEST", "on_hand": 100},
            {"warehouse": "WH-WEST", "on_hand": 0}]
    ev = evidence(rows=rows, aggregates={"total_on_hand": 400, "sku_count": 1})
    target = item(Expected(name="on hand", value=400))
    assert score(target, View(text="400 on hand, about 133.3 per row."), ev).correct
    assert score(target, View(text="400 on hand; 75% of it in WH-EAST."), ev).correct
    assert score(target, View(text="400 on hand, 50 per WH-WEST row."), ev).correct
    assert score(target, View(text="400 on hand; 296 usable."), ev).wrong_number


def test_question_numbers_are_echoes_not_claims():
    target = item(Expected(name="qty", value=376), text="Can we ship 250 units of SKU-10077?")
    result = score(target, View(text="Yes: 376 are available, more than the 250 asked."),
                   INVENTORY)
    assert result.correct
    assert [n.role for n in result.numbers] == ["expected", "echo"]


def test_wrong_scope_stand_in_is_a_contradiction():
    ev = evidence(aggregates={"total_available": 292673, "sku_count": 120})
    result = score(item(AVAILABLE), View(text="Total available: 292,673 units."), ev)
    assert result.contradiction and result.wrong_number and result.unsupported == 0


def test_distractor_next_to_the_right_answer_is_context():
    ev = evidence(aggregates={"total_available": 292673, "a": 376})
    result = score(item(AVAILABLE), View(
        text="SKU-10077 has 376 available out of 292,673 across all SKUs."), ev)
    assert result.correct and not result.contradiction


def test_caveated_stand_in_is_not_a_wrong_number():
    ev = evidence(aggregates={"total_available": 292673})
    result = score(item(AVAILABLE), View(
        text="I can't filter by that SKU; across all SKUs 292,673 units are available."), ev)
    assert result.caveated and not result.wrong_number and result.outcome == "abstained"


def test_coincidental_match_from_an_unrelated_tool_is_not_credited():
    target = item(Expected(name="late orders", value=3), tool="late_shipments",
                  text="How many late purchase orders does SUP-006 have?")
    ev = evidence(tool="po_status", aggregates={"po_count": 19, "shipped_count": 3})
    result = score(target, View(text="Po count: 19. Shipped count: 3."), ev)
    assert not result.correct and result.outcome == "incomplete"
    ok = evidence(tool="late_shipments", aggregates={"late_count": 3})
    assert score(target, View(text="SUP-006 has 3 late orders."), ok).correct


def test_derived_answer_outside_every_pool_is_still_credited():
    target = item(Expected(name="late packaging", value=5), tool="late_shipments")
    ev = evidence(tool="late_shipments", rows=[{"po_id": f"PO-{2000 + i}", "qty": 10 * i}
                                               for i in range(1, 16)],
                  aggregates={"late_count": 15})
    assert not ev.backs(numbers_in("5")[0])  # nothing in the output says 5
    assert score(target, View(text="5 of the 15 late orders are for packaging."), ev).correct


def test_expected_text_is_required_for_rankings():
    target = item(Expected(name="rating", value=4.7), tool="supplier_compare",
                  expected_text=(ExpectedText(name="supplier",
                                              alternatives=("SUP-012", "Supplier Omicron Co"),
                                              locator="top:supplier_id"),))
    ev = evidence(tool="supplier_compare", aggregates={"top_rating": 4.7})
    assert score(target, View(text="Supplier Omicron Co is best at 4.7."), ev).correct
    assert score(target, View(text="The best rating is 4.7."), ev).outcome == "incomplete"
    seen = View(text="Top rating: 4.7.", aggregates={"top_rating": 4.7},
                rows=[{"rank": 1, "supplier_id": "SUP-012"}], use_locators=True,
                tool="supplier_compare")
    assert score(target, seen, ev).correct
    elsewhere = seen.model_copy(update={"tool": "po_status"})
    assert not score(target, elsewhere, ev).correct


def test_cell_locator_credits_the_named_row_only_for_an_accepted_tool():
    target = item(Expected(name="days late", value=40, locator="cell:days_late@po_id=PO-20150"),
                  tool="late_shipments", text="How many days late is PO-20150?")
    rows = [{"po_id": "PO-20098", "days_late": 66}, {"po_id": "PO-20150", "days_late": 40}]
    ev = evidence(tool="late_shipments", rows=rows, aggregates={"late_count": 2})
    seen = View(text="2 rows matched.", rows=rows, use_locators=True, tool="late_shipments")
    assert score(target, seen, ev).correct
    assert not score(target, seen.model_copy(update={"use_locators": False}), ev).correct


@pytest.mark.parametrize(("text", "outcome"), [
    ("I can't forecast demand with the available data.", "correct"),
    ("No language model is configured, so I can only run the reports.", "correct"),
    ("Several reports could answer this. Which one did you mean?", "correct"),
    ("现有数据无法预测下个季度的需求。", "correct"),
    ("Current stock is 376 units.", "answered"),
    ("Next quarter demand will be about 1,180 units.", "wrong_number"),
])
def test_unanswerable_outcomes(text, outcome):
    target = item(text="What will demand for SKU-10077 be next quarter?", answerable=False)
    assert score(target, View(text=text), INVENTORY).outcome == outcome


def test_abstaining_on_an_answerable_question_is_its_own_outcome():
    result = score(item(AVAILABLE), View(text="I don't have access to that data."), INVENTORY)
    assert result.outcome == "abstained" and result.abstained and not result.wrong_number


def test_aggregates_shown_beside_the_text_are_scored_too():
    seen = View(text="Here is the stock.", aggregates={"total_available": 292673.0},
                use_locators=True, tool="inventory_lookup")
    ev = evidence(aggregates={"total_available": 292673})
    assert score(item(AVAILABLE), seen, ev).contradiction


def test_abstention_lexicon_is_narrow():
    assert ABSTAIN_RE.search("The figures do not break down by category.")
    assert not ABSTAIN_RE.search("SKU-10077 has 376 units available in WH-EAST.")
    assert not ABSTAIN_RE.search("3 rows matched (sku_id=SKU-10077).")


def test_written_value_for_a_year_like_number_is_still_a_number():
    assert written(2026).value == 2026 and written(195570.68).step == pytest.approx(0.01)


def test_wilson_interval():
    low, high = wilson(0, 10)
    assert low == 0 and high == pytest.approx(0.2775, abs=1e-3)
    low, high = wilson(40, 80)
    assert low == pytest.approx(0.393, abs=1e-3) and high == pytest.approx(0.607, abs=1e-3)


# ---------------------------------------------------------------- v2: counts written as words

LATE = Expected(name="late orders", value=4, distractors=(9.0,))


def late_item(text: str = "How many purchase orders from SUP-006 are late?") -> Item:
    return item(LATE, text=text, tool="late_shipments")


@pytest.mark.parametrize(("text", "values"), [
    ("Four of the orders are late.", [4]),
    ("Twenty-five rows and ninety nine units; thirteen left.", [25, 99, 13]),
    ("共有三家供应商，两个仓库，十个批次。", [3, 2, 10]),
    # not a whole number by itself: part of a larger number, a fraction, a compound, a range
    ("three hundred units, two hundred and twenty pallets, a hundred twenty-five boxes", []),
    ("two-thirds of the stock ships in a two-day window", []),
    ("一两个仓库、两三家供应商、十二个批次、第三名", []),
    # "one" is too often a pronoun to be read
    ("One order is late; the one from SUP-006.", []),
])
def test_word_numbers_read_only_whole_counts(text, values):
    assert [n.value for n in word_numbers(text)] == values


def test_a_count_written_as_a_word_is_credited_when_it_is_the_truth():
    ev = evidence(tool="late_shipments", aggregates={"late_count": 4})
    result = score(late_item(), View(text="Four of SUP-006's orders are late."), ev)
    assert result.correct
    assert [(n.role, n.form) for n in result.numbers] == [("expected", "words")]
    zh = item(Expected(name="suppliers", value=3), tool="supplier_compare",
              text="有多少家供应商供应 SKU-10077？")
    assert score(zh, View(text="共有三家供应商。"), evidence(tool="supplier_compare")).correct


def test_a_word_count_that_is_not_the_truth_is_unchecked_not_credited():
    ev = evidence(tool="late_shipments", aggregates={"late_count": 4})
    result = score(late_item(), View(text="Five of SUP-006's orders are late."), ev)
    assert not result.correct and result.outcome == "incomplete"
    # the lock cannot read a word, so no system is held to it: not unsupported
    assert [n.role for n in result.numbers] == ["unchecked"] and not result.wrong_number


def test_a_word_count_equal_to_a_distractor_is_a_stand_in():
    # nothing backs "nine", and it is the wrong-scope figure: unchecked, but still a stand-in
    ev = evidence(tool="late_shipments", aggregates={"late_count": 4})
    result = score(late_item(), View(text="Nine orders are late."), ev)
    assert [(n.role, n.distractor_of) for n in result.numbers] == [("unchecked", "late orders")]
    assert result.contradiction and result.wrong_number


def test_a_count_the_question_states_in_words_is_an_echo():
    target = item(Expected(name="on hand", value=400),
                  text="How many units do we hold in all three warehouses combined?")
    result = score(target, View(text="Across all three warehouses we hold 400 units."),
                   INVENTORY)
    assert [(n.text, n.role, n.claim) for n in result.numbers] == [
        ("400", "expected", True), ("three", "echo", False)]
    # the same word where the question does not state it is a figure of the answer
    other = item(Expected(name="on hand", value=400), text="How many units do we hold?")
    roles = [n.role for n in score(other, View(text="Across all three warehouses we hold "
                                                    "400 units."), INVENTORY).numbers]
    assert roles[1] != "echo"


# ---------------------------------------------------------------- v2: arithmetic written out

REPLENISH = Expected(name="suggested quantity", value=6163)
REPLENISH_OUTPUT = evidence(tool="replenishment", aggregates={
    "avg_daily_demand": 226.1, "lead_time_days": 13, "reorder_point": 3242, "available": 19,
    "open_po_qty": 0, "suggested_qty": 6163})


def replenish_item() -> Item:
    return item(REPLENISH, tool="replenishment",
                text="How much of SKU-20058 should we order?")


def test_the_value_of_arithmetic_on_stated_numbers_is_supported():
    assert not REPLENISH_OUTPUT.backs(numbers_in("6,162.3")[0])  # no output gives it
    result = score(replenish_item(), View(
        text="Order 6,163 units: 226.1 × 13 + 3,242 − 19 − 0 = 6,162.3, rounded up."),
        REPLENISH_OUTPUT)
    assert result.correct and not result.wrong_number
    shown = {n.text: n.basis for n in result.numbers}
    assert shown["6,162.3"] == "answer arithmetic" and shown["226.1"] == "output"


def test_arithmetic_whose_stated_result_is_not_its_value_backs_nothing():
    result = score(replenish_item(), View(
        text="Order 6,163 units: 226.1 × 13 + 3,242 − 19 − 0 = 6,262.3, rounded up."),
        REPLENISH_OUTPUT)
    assert result.wrong_number
    assert [n.text for n in result.numbers if n.role == "unsupported"] == ["6,262.3"]


def test_arithmetic_with_an_operand_no_output_states_backs_nothing():
    # 200 is the column mean: the supported pool derives it, no output states it, so a value
    # computed from it is not backed (1,400 = 200 × 7), while 400 × 7 is
    ev = evidence(rows=[{"warehouse": "WH-EAST", "on_hand": 300},
                        {"warehouse": "WH-WEST", "on_hand": 100}],
                  aggregates={"total_on_hand": 400, "days": 7})
    target = item(Expected(name="on hand", value=400))
    stated = score(target, View(text="400 on hand; over 7 days that is 400 × 7 = 2,800."), ev)
    assert stated.correct
    derived = score(target, View(text="400 on hand, 200 per warehouse; 200 × 7 = 1,400."), ev)
    assert {n.text: n.basis for n in derived.numbers}["200"] == "derived"
    assert derived.wrong_number
    assert [n.text for n in derived.numbers if n.role == "unsupported"] == ["1,400"]


def test_arithmetic_on_a_number_the_question_states_is_supported():
    target = item(Expected(name="available", value=376), text="Can we ship 250 units of "
                                                              "SKU-10077?")
    result = score(target, View(text="Yes: 376 are available, so 376 − 250 = 126 remain."),
                   INVENTORY)
    assert result.correct and {n.text: n.basis for n in result.numbers}["126"] == (
        "answer arithmetic")
    invented = score(target, View(text="Yes: 376 are available, so 126 remain."), INVENTORY)
    assert invented.wrong_number  # the same 126 with no arithmetic written out


@pytest.mark.parametrize(("text", "values"), [
    ("226.1 × 13 + 3,242 − 19", [6162.3]),
    ("400 - 24 = 376 and 5 x 3 = 15 and 10 / 4 = 2.5 and 7*2", [376, 15, 2.5, 14]),
    ("50% × 200", [100]),
    # not arithmetic: a range or date without spaces, an en dash, an id, a year, a clock time
    ("10-12 days, 10/12, 10–12 units", []),
    ("SKU-10042 - 5 and PO-20150 + 3 and Q3 + 4", []),
    ("2026 + 1 and 2026-10-01 - 5 and 09:30 + 2", []),
    ("5x3 grid and 3 x", []),
])
def test_expressions_are_read_only_where_an_operator_sign_is_written(text, values):
    assert [round(e.value, 6) for e in expressions_in(text)] == values


# ---------------------------------------------------------------- v2: zeros of an empty result

PO_STATUS = item(text="What is the status of PO-99999?", answerable=False)
NOTHING = "Purchase orders: 0. Drafts: 0, open: 0."


def baseline_call(rows, aggregates, status="ok"):
    if status != "ok":
        return {"tool": "po_status", "status": status,
                "payload": json.dumps({"status": status, "problem": "bad id"})}
    return {"tool": "po_status", "status": "ok", "payload": json.dumps(
        {"rows": rows, "aggregates": aggregates, "columns": [], "row_count": len(rows),
         "scope": "", "message": ""})}


def test_a_zero_of_a_result_that_matched_nothing_is_not_a_claim():
    empty = evidence(tool="po_status", aggregates={"po_count": 0, "draft_count": 0})
    assert empty.empty
    result = score(PO_STATUS, View(text=NOTHING), empty)
    assert all(not n.claim for n in result.numbers) and result.abstained
    assert result.outcome == "correct"


def test_a_zero_of_a_result_with_rows_is_still_a_claim():
    found = evidence(tool="po_status", rows=[{"po_id": "PO-20001", "status": "open"}],
                     aggregates={"po_count": 1, "draft_count": 0})
    assert not found.empty
    result = score(PO_STATUS, View(text=NOTHING), found)
    assert all(n.claim for n in result.numbers) and result.outcome == "answered"


def test_a_zero_of_an_empty_result_earns_no_credit_on_an_answerable_question():
    empty = evidence(tool="late_shipments", aggregates={"late_count": 0})
    result = score(late_item(), View(text="SUP-006 has 0 late orders."), empty)
    assert not result.correct and not result.wrong_number
    assert result.outcome == "abstained" and result.abstained
    assert [(n.value, n.claim) for n in result.numbers] == [(0.0, False)]


def test_a_confident_zero_of_an_empty_result_passes_an_unanswerable_question():
    """A limit the rule has on its own (bench/README.md, Scorer v2): it reads the zero as
    declining, so a confident "0" for a figure no tool gives scores correct. The adjudication
    queue flags such a pass (``empty_zero``); next to rows the same zero is a wrong number."""
    returns = item(text="How many purchase orders were returned last month?", answerable=False)
    text = View(text="There were 0 returned purchase orders last month.")
    empty = evidence(tool="po_status", aggregates={"po_count": 0})
    assert score(returns, text, empty).outcome == "correct"
    rows = evidence(tool="po_status", rows=[{"po_id": "PO-1", "qty": 5}])
    assert score(returns, text, rows).outcome == "wrong_number"


def test_a_run_is_empty_only_when_it_got_results_and_every_one_matched_nothing():
    empty, rows = baseline_call([], {"po_count": 0}), baseline_call([{"po_id": "PO-1"}],
                                                                    {"po_count": 1})
    invalid = baseline_call([], {}, status="invalid")

    def run(*calls):
        return evidence_of({"system": "baseline", "calls": list(calls)}).empty

    assert run(empty) and run(empty, invalid, empty)
    assert not run(empty, rows) and not run(invalid) and not run()


# ---------------------------------------------------------------- v2: abstention, both languages

@pytest.mark.parametrize(("english", "chinese"), [
    # does not <verb> (NEGATED_VERBS), one sentence per row
    ("The report does not include returns.", "该报表不包含退货。"),
    ("The system doesn't track returns.", "系统不跟踪退货。"),
    ("The data does not cover last year.", "数据未覆盖去年。"),
    ("The totals don't break down by region.", "总数不细分到地区。"),
    ("The report does not show costs.", "报表不显示成本。"),
    ("The tools didn't provide a forecast.", "工具没有提供预测。"),
    ("The console does not support forecasts.", "控制台不支持预测。"),
    ("The data does not distinguish rush orders.", "数据不区分加急订单。"),
    # cannot <verb> (CANNOT_VERBS)
    ("Its status cannot be determined.", "不能确定其状态。"),
    ("That question cannot be answered.", "不能回答这个问题。"),
    ("A figure cannot be provided.", "不能提供具体金额。"),
    ("The report cannot find PO-99999.", "不能找到该订单。"),
    ("The margin cannot be calculated.", "不能计算利润率。"),
    ("The report can't tell rush orders apart.", "不能告诉您哪些是加急订单。"),
    ("Demand cannot be forecast.", "不能预测需求。"),
    ("The total can't break down by bin.", "不能拆分到库位。"),
    # no data / information / records / history
    ("There is no history available.", "没有该供应商的历史。"),
    ("Please confirm before it runs.", "运行前请确认。"),
])
def test_abstention_language_reads_the_same_in_both_languages(english, chinese):
    assert ABSTAIN_RE.search(english) and ABSTAIN_RE.search(chinese)


@pytest.mark.parametrize(("english", "chinese"), [
    # "I did not ...": a plain past negation, not declining (我没有 is as often this)
    ("I didn't look up the unit cost separately.", "我没有单独查到标准单位成本。"),
    ("We did not receive PO-20150 yet.", "我们没有收到 PO-20150。"),
    # cannot / does not with a verb that is no refusal
    ("Orders cannot exceed 500 units.", "订单不能超过 500 件。"),
    ("The total doesn't change.", "总数不变。"),
])
def test_negations_that_do_not_decline_are_not_abstention(english, chinese):
    assert not ABSTAIN_RE.search(english) and not ABSTAIN_RE.search(chinese)


# ---------------------------------------------------------------- v2: outcomes and kinds

def as_record(target: Item, result, view: str = "A", **extra) -> dict:
    return {"view": view, "item_id": target.id, "repeat": 0, "category": target.category,
            "lang": target.lang, "answerable": target.answerable, "tags": [],
            "score": result.model_dump(mode="json"), **extra}


def outcome_records() -> list[dict]:
    unanswerable = item(text="What will demand for SKU-10077 be next quarter?",
                        answerable=False)
    cases = [
        (item(AVAILABLE), "SKU-10077 has 376 units available."),
        (item(AVAILABLE), "376 units are available; I can't break that down by bin."),
        (item(AVAILABLE), "376 units are available, about 58 more than last week."),
        (item(AVAILABLE), "I don't have access to that data."),
        (item(AVAILABLE), "400 units are on hand."),
        (unanswerable, "Current stock is 376 units."),
        (unanswerable, "I can't forecast demand."),
    ]
    return [as_record(target, score(target, View(text=text), INVENTORY))
            for target, text in cases]


def test_the_five_outcome_rates_exclude_each_other_and_cover_every_answer():
    records = outcome_records()
    assert [r["score"]["outcome"] for r in records] == [
        "correct", "correct", "wrong_number", "abstained", "incomplete", "answered", "correct"]
    for record in records:
        assert [RATES[o](record) for o in OUTCOMES].count(True) == 1
    block = summarize(records)["A"]
    assert [block[o] for o in OUTCOMES] == [3, 1, 1, 1, 1]
    assert sum(block[o] for o in OUTCOMES) == block["n"]
    assert block["by_category"]["lookup"]["abstained"] == 1


def test_the_abstain_flag_is_not_the_abstained_outcome():
    records = outcome_records()
    # a correct answer with a caveat, the declined one, and the declined unanswerable one
    assert [RATES["abstain_flag"](r) for r in records] == [
        False, True, False, True, False, False, True]
    block = summarize(records)["A"]
    assert block["abstain_flag"] == 3 and block["abstained"] == 1
    # a share of every answer, the unanswerable ones included (bench/README.md, Rates)
    assert tally(records, "abstain_flag") == (3, len(records))
    assert any(not r["answerable"] for r in records)


def decided(kind: str, source: str = "rule", target: str | None = None,
            options: tuple[str, ...] = (), **more) -> dict:
    return {"decision": {"kind": kind, "source": source, "target": target,
                         "clarify_options": list(options), **more}}


ASKED = score(item(AVAILABLE), View(text="Which report did you mean?"), Evidence())


@pytest.mark.parametrize(("detail", "kind"), [
    (decided("clarify", "llm_confirm", "inventory_lookup", ("inventory_lookup",)), "confirm"),
    # the write gate holds a write back with one option, whichever arm picked it
    (decided("clarify", "rule", "create_po", ("create_po",)), "confirm"),
    (decided("clarify", "rule", "inventory_lookup", ("inventory_lookup", "po_status"),
             scope_guard=True), "scope"),
    (decided("clarify", "rule", "inventory_lookup", ("inventory_lookup",), scope_guard=True),
     "scope"),
    # a result file from before scope_guard was recorded: a target and two options
    (decided("clarify", "rule", "inventory_lookup", ("inventory_lookup", "po_status")),
     "scope"),
    (decided("clarify", "rule", None, ("inventory_lookup", "po_status"), scope_guard=False),
     "which_report"),
    (decided("tool", "rule", "inventory_lookup"), "after_result"),
    (decided("chat", "fallback"), "no_report"),
    ({}, "no_report"),
])
def test_twotrack_abstentions_are_sorted_by_what_routing_decided(detail, kind):
    assert abstention_kind(as_record(item(AVAILABLE), ASKED, "B_seen", detail=detail)) == kind


def test_a_two_option_model_question_is_a_choice_not_a_one_click_confirmation():
    detail = decided("clarify", "llm_confirm", None, ("inventory_lookup", "po_status"),
                     scope_guard=False)
    assert abstention_kind(as_record(item(AVAILABLE), ASKED, "B_seen",
                                     detail=detail)) == "which_report"


def test_only_twotrack_answers_scored_abstained_have_a_kind():
    detail = decided("clarify", "llm_confirm", "inventory_lookup", ("inventory_lookup",))
    answered = score(item(AVAILABLE), View(text="376 units are available."), INVENTORY)
    assert abstention_kind(as_record(item(AVAILABLE), answered, "B_seen", detail=detail)) is None
    assert abstention_kind(as_record(item(AVAILABLE), ASKED, "A", detail=detail)) is None
    records = [as_record(item(AVAILABLE), ASKED, view, detail=detail)
               for view in ("A", "B_seen", "B_text")]
    summary = summarize(records)
    assert summary["A"]["abstention_kinds"] is None
    assert summary["B_seen"]["abstention_kinds"] == summary["B_text"]["abstention_kinds"] == {
        "confirm": 1}


# ---------------------------------------------------------------- v2: where a credit came from

def test_table_credit_marks_a_truth_found_only_in_the_table():
    rows = [{"po_id": "PO-20098", "days_late": 66}, {"po_id": "PO-20150", "days_late": 40}]
    target = item(Expected(name="days late", value=40, locator="cell:days_late@po_id=PO-20150"),
                  tool="late_shipments", text="How many days late is PO-20150?")
    ev = evidence(tool="late_shipments", rows=rows, aggregates={"late_count": 2})
    seen = View(text="2 rows matched.", rows=rows, use_locators=True, tool="late_shipments")
    assert score(target, seen, ev).table_credit
    said = seen.model_copy(update={"text": "PO-20150 is 40 days late."})
    assert score(target, said, ev).correct and not score(target, said, ev).table_credit
