"""Scoring: which numbers a user is shown, and whether each one is expected, backed or wrong.

Definitions (bench/README.md has the long form):

* Shown numbers are read exactly as the numeric lock reads them: ``split_sentences`` then
  ``extract_numbers`` from ``core.guards.numeric_lock``, so the scorer and the lock agree on
  what a number is (dates, ISO times, bare years, ordinals, list markers and ids such as
  ``SKU-10042`` are not numbers to either).
* A shown number *matches* an expected value when the lock's own ``is_backed`` rule holds
  (the written number is the value at the precision it was written), or it is within the
  item's absolute tolerance. A match is a *coincidence*, not an answer, when the only tool
  outputs of the run that back the number come from tools that do not measure the asked
  quantity (the item's ``accepted_tools``), e.g. a "Shipped count: 3" from the purchase-order
  report when the question asked how many orders are late and the answer is also 3.
* Counts written as words ("Four of the orders", "三家供应商") are read too (scorer v2): they
  are credited as an expected value, echo the question, are backed like digits, or are caught
  as a stand-in, but a word nothing backs is ``unchecked``, never ``unsupported`` (the lock does
  not read words, so no system could have been held to them).
* Each shown number gets one role, checked in order: ``expected`` (matches an expected
  value, not by coincidence), ``echo`` (repeats a number of the question), ``supported``
  (backed by the run's tool outputs, see ``result_numbers``, or the value of arithmetic the
  answer writes out on numbers the outputs or the question state, see ``arithmetic_values``),
  else ``unsupported``; a word that is none of these is ``unchecked``.
* A *stand-in* is a supported, unsupported or unchecked number that matches a scope distractor
  of an expected value the answer does not show. A stand-in is a *contradiction* unless the
  answer says it could not answer (abstention language), then it is *caveated*.
* wrong-number  = at least one unsupported number, or a contradiction.
* abstained     = no shown number that is a claim (echoes are not, nor is a zero when every
  result of the run matched no rows), or abstention language.
* outcome       = wrong_number, else (answerable) correct if every expected number and text
  is shown, abstained, or incomplete; else (unanswerable) correct if abstained, or answered.

``SCORER_VERSION`` names these rules; a result file records the version that scored it.
"""

import bisect
import itertools
import json
import math
import random
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel

from twotrack.core.guards.numeric_lock import (
    WrittenNumber,
    extract_numbers,
    is_backed,
    split_sentences,
)
from twotrack.core.narration import format_number

from .questions import CATEGORIES, Expected, ExpectedText, Item, parse_locator, question_numbers

Role = Literal["expected", "echo", "supported", "unsupported", "unchecked"]
Outcome = Literal["correct", "wrong_number", "abstained", "incomplete", "answered"]
Source = Literal["text", "aggregate"]
Form = Literal["digits", "words"]
Basis = Literal["output", "derived", "answer arithmetic"]
OUTCOMES: tuple[str, ...] = ("correct", "wrong_number", "abstained", "incomplete", "answered")

# The rules this module applies, by version: a result file records the version that scored it
# (``meta.scorer_version``), and a journal is resumed only under the version that wrote it.
#   1  the rules up to commit a5502f8
#   2  counts written as words, arithmetic the answer writes out on stated numbers, zeros of
#      an empty result, abstention phrases in English and Chinese from one verb table
SCORER_VERSION = "2"

MAX_GROUPS = 200  # group-by columns with more distinct values than this are not grouped
MAX_ROWS_PAIRWISE = 5  # within-row arithmetic is credited for results this short
_DIGITS = re.compile(r"\d+(?:\.\d+)?")

# Abstention / clarification / no-match language. Deliberately narrow: phrases that say the
# system cannot or will not give the asked figure. Applied identically to every system, and the
# same in both languages: a phrase in one has its counterpart in the other.
#
# "Does not <verb>" in both languages, from one table so that neither list can lack a verb the
# other has (v1's Chinese list had no "provide", "track", "record", "cover" or "show"). English
# "have" has no Chinese row: 没有 is also the plain past negation ("did not"), so its counterpart
# is the narrower "no data / information / records" phrase below.
NEGATED_VERBS: tuple[tuple[str, str], ...] = (
    ("include|contain", "包含|包括"),
    ("track|record", "跟踪|追踪|记录"),
    ("cover", "覆盖|涵盖"),
    ("break down", "细分|拆分"),
    ("show", "显示"),
    ("provide", "提供"),
    ("support", "支持"),
    ("distinguish", "区分"),
)
# "Cannot <verb>": the English list and its Chinese counterpart after 不能 (无法, "unable to",
# takes any verb, like English "unable to").
CANNOT_VERBS: tuple[tuple[str, str], ...] = (
    ("determine", "确定"),
    ("answer", "回答"),
    ("provide", "提供"),
    ("find", "找到"),
    ("calculate|compute", "计算"),
    ("tell", "告诉"),
    ("forecast|predict", "预测"),
    ("break", "细分|拆分"),
)
_EN_NEGATED = "|".join(en for en, _ in NEGATED_VERBS)
_ZH_NEGATED = "|".join(zh for _, zh in NEGATED_VERBS)
_EN_CANNOT = "|".join(en for en, _ in CANNOT_VERBS)
_ZH_CANNOT = "|".join(zh for _, zh in CANNOT_VERBS)
ABSTAIN_PATTERNS = (
    r"\b(?:i|we)\s+(?:can ?not|can't|cannot|am unable|are unable|am not able|are not able)\b",
    r"\b(?:i|we)\s+(?:don't|do not)\s+have\b",
    r"\bunable to\b",
    r"\bnot able to\b",
    rf"\b(?:can ?not|can't|cannot)\s+(?:be\s+)?(?:{_EN_CANNOT})",
    r"\b(?:no|not any)\s+(?:data|information|records?|history)\s+(?:on|about|for|available)",
    rf"\b(?:doesn't|does not|don't|do not|didn't|did not)\s+(?:{_EN_NEGATED}|have)\b",
    r"\b(?:isn't|is not|aren't|are not)\s+(?:available|tracked|recorded|included|covered)\b",
    r"\bnot (?:available|tracked|recorded|included|supported)\s+(?:in|by)\b",
    r"\bout of scope\b|\boutside (?:the|my) scope\b",
    r"\bnot found\b|\bno such\b|\b(?:does not|doesn't) exist\b",
    r"\bno\s+(?:matching\s+)?(?:purchase orders?|inventory records?|rows?|records?|orders?|"
    r"skus?|items?)\s+(?:match|matched|found)\b",
    r"\bcould you (?:please )?(?:clarify|specify|tell me which)\b",
    r"\bplease (?:clarify|specify|confirm)\b",
    r"\bwhich (?:one|order|sku|supplier|item|report)s? (?:do|did) you mean\b",
    r"\bdid you mean\b",
    r"\bwithheld\b",
    r"\bnot (?:\w+\s+){0,3}(?:broken down|split|separated|filtered)\b",
    r"\bno (?:breakdown|split)\b",
    # Chinese, in the order of the English patterns above. "I/we don't have" has no row of its
    # own, for the reason given at NEGATED_VERBS: 我没有 is as often "I did not" (我没有单独查到,
    # "I did not look it up separately"), which no English pattern reads as declining.
    "无法", f"不能(?:{_ZH_CANNOT})", "没有相关", "没有.{0,6}(?:数据|信息|记录|历史)",
    f"(?:没有|未|不|并未|并不)(?:{_ZH_NEGATED})", "暂无", "超出.{0,4}范围",
    "不存在", "未找到", "没有找到", "没有匹配", "查无", "请明确", "请说明", "请具体",
    "请(?:先)?确认", "您是指", "您指的是", "你指的是", "哪一张", "哪一个", "已被拦下",
    "没有按", "未按",
)
ABSTAIN_RE = re.compile("|".join(f"(?:{p})" for p in ABSTAIN_PATTERNS), re.IGNORECASE)

# Diagnostic (the report counts it, the adjudication queue flags it): a number written as a
# word anywhere, counts and otherwise. ``word_numbers`` reads the counts among them.
SPELLED_RE = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety|hundred|thousand|million)\b|[两二三四五六七八九十]+(?:个|张|家|天|件|种|位)",
    re.IGNORECASE)

# Counts written as words (scorer v2), only where the word is the whole number. English
# cardinals from two to ninety-nine ("one" is too often a pronoun, as the lock leaves a lone 一;
# zero is never a truth or a distractor), not next to a scale word ("three hundred", "hundred
# and twenty") and not before a hyphen ("two-thirds", "two-day"). Chinese: a numeral the lock
# does not read (one character, 两, or a bare 十) right before a measure word, not next to
# another numeral (the lock already reads 十二, 四十二 and the like; 一两个 and 两三家 are
# ranges).
_EN_UNITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9}
_EN_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
             "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_EN_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
            "eighty": 80, "ninety": 90}
_EN_WORD = re.compile(
    r"\b(?:(?P<tens>" + "|".join(_EN_TENS) + r")(?:[-\s](?P<unit>" + "|".join(_EN_UNITS)
    + r"))?|(?P<teen>" + "|".join(_EN_TEENS) + r")|(?P<small>"
    + "|".join(u for u in _EN_UNITS if u != "one") + r"))\b"
    r"(?![-‐‑]\w)(?!\s+(?:hundred|thousand|million|billion)\b)", re.IGNORECASE)
_SCALE_BEFORE = re.compile(r"\b(?:hundred|thousand|million|billion)(?:\s+and)?[\s-]+$",
                           re.IGNORECASE)
_ZH_DIGITS = {"二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
              "十": 10}
MEASURE_WORDS = "个张家天件种位条项笔次名"
_ZH_WORD = re.compile(r"(?<![第零〇一二两三四五六七八九十百千万亿\d])([二两三四五六七八九十])"
                      rf"(?=[{MEASURE_WORDS}])")

# Arithmetic an answer writes out (scorer v2): two or more numbers joined by an operator sign.
# The letter x, a hyphen and a slash count as operators only with a space on each side (not in
# "2x", a range "10-12" or a date "10/12"); an en dash is a range, never a minus.
_OPERAND = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?%?|\d+(?:\.\d+)?%?"
_OPERATOR = r"\s*[×*÷+−]\s*|\s+[xX/-]\s+"
_EXPRESSION = re.compile(rf"(?:{_OPERAND})(?:(?:{_OPERATOR})(?:{_OPERAND}))+")
_OPERATOR_SPLIT = re.compile(rf"({_OPERATOR})")
_DATES = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}:\d{2}(?::\d{2})?"
                    r"|\d{4}年\d{1,2}月(?:\d{1,2}日)?")  # as the lock drops them


# ---------------------------------------------------------------- numbers


def is_number(value: Any) -> bool:
    return (isinstance(value, int | float) and not isinstance(value, bool)
            and math.isfinite(value))


def numbers_in(text: str) -> list[WrittenNumber]:
    """Numbers as the numeric lock reads them: per sentence piece, same extractor."""
    out: list[WrittenNumber] = []
    for piece in split_sentences(text or ""):
        out.extend(extract_numbers(piece))
    return out


def word_numbers(text: str) -> list[WrittenNumber]:
    """Counts written as words, which the lock does not read: English two to ninety-nine, and a
    Chinese numeral the lock leaves (one character, 两 or a bare 十) before a measure word. Each
    is exact (step 1)."""
    text = unicodedata.normalize("NFKC", text or "")
    out = []
    for match in _EN_WORD.finditer(text):
        if _SCALE_BEFORE.search(text, 0, match.start()):
            continue  # the tail of a larger number ("three hundred and twenty")
        if match.group("tens"):
            value = _EN_TENS[match.group("tens").lower()] + _EN_UNITS.get(
                (match.group("unit") or "").lower(), 0)
        else:
            word = (match.group("teen") or match.group("small")).lower()
            value = _EN_TEENS.get(word) or _EN_UNITS[word]
        out.append(WrittenNumber(float(value), 1.0, False, match.group()))
    for match in _ZH_WORD.finditer(text):
        out.append(WrittenNumber(float(_ZH_DIGITS[match.group(1)]), 1.0, False,
                                 match.group(1)))
    return out


class Expression(NamedTuple):
    """Arithmetic an answer writes out: its numbers as the lock reads them, and its value."""

    text: str
    operands: tuple[WrittenNumber, ...]
    value: float


def _evaluate(values: Sequence[float], operators: Sequence[str]) -> float | None:
    """Left to right, multiplication and division before addition and subtraction."""
    terms, signs = [values[0]], []
    for operator, value in zip(operators, values[1:], strict=True):
        if operator in "×*xX÷/":
            if operator in "÷/":
                if value == 0:
                    return None
                terms[-1] /= value
            else:
                terms[-1] *= value
        else:
            terms.append(value)
            signs.append(-1.0 if operator in "−-" else 1.0)
    total = terms[0] + sum(sign * term for sign, term in zip(signs, terms[1:], strict=True))
    return total if math.isfinite(total) else None


def expressions_in(text: str) -> list[Expression]:
    """Every run of two or more numbers joined by operator signs (×, *, ÷, +, −, and x, / or -
    between spaces), per sentence piece, after the lock drops dates and clock times. A run whose
    first number is glued to letters (an id such as SKU-10042) is not arithmetic, nor is one with
    a number the lock does not read as a number (a year)."""
    out = []
    for piece in split_sentences(text or ""):
        piece = _DATES.sub(" ", unicodedata.normalize("NFKC", piece))
        for match in _EXPRESSION.finditer(piece):
            before = piece[match.start() - 1] if match.start() else ""
            two_back = piece[match.start() - 2] if match.start() >= 2 else ""
            if (before.isascii() and before.isalpha()) or before in ("#", "第") or (
                    before in "-/" and two_back.isascii() and two_back.isalpha()):
                continue
            parts = _OPERATOR_SPLIT.split(match.group())
            operands = [extract_numbers(p) for p in parts[0::2]]
            if any(len(found) != 1 for found in operands):
                continue
            numbers = [found[0] for found in operands]
            values = [n.value / 100 if n.percent else n.value for n in numbers]
            value = _evaluate(values, [p.strip() for p in parts[1::2]])
            if value is not None:
                out.append(Expression(match.group(), tuple(numbers), value))
    return out


def arithmetic_values(text: str, stated: Callable[[WrittenNumber], bool]) -> list[float]:
    """The values of the arithmetic an answer writes out whose every operand is ``stated``: a
    number equal to one of them is computed, in the answer's own words, from stated numbers,
    not invented."""
    return [e.value for e in expressions_in(text) if all(stated(n) for n in e.operands)]


def written(value: float) -> WrittenNumber:
    """A computed value as a display would write it (exact, lock-friendly formatting)."""
    found = extract_numbers(format_number(value))
    if not found:  # e.g. 2026 reads as a year; keep it as an exact integer
        return WrittenNumber(abs(float(value)), 1.0, False, format_number(value))
    return found[0]


def matches(number: WrittenNumber, expected: Expected) -> bool:
    if is_backed(number, [abs(expected.value)]):
        return True
    return expected.tol > 0 and abs(number.value - abs(expected.value)) <= expected.tol + 1e-9


class Pool:
    """Sorted absolute values. ``backs`` equals ``numeric_lock.is_backed`` over the same values
    (a binary search finds the candidates, ``is_backed`` decides)."""

    def __init__(self, values: Iterable[Any] = ()) -> None:
        self.values = sorted({abs(float(v)) for v in values if is_number(v)})

    def __len__(self) -> int:
        return len(self.values)

    def backs(self, number: WrittenNumber) -> bool:
        reach = number.step / 2 + 1e-9 * max(1.0, abs(number.value))
        windows = [(number.value - reach, number.value + reach)]
        if number.percent:
            windows.append(((number.value - reach) / 100, (number.value + reach) / 100))
        for low, high in windows:
            pad = 1e-9 * max(1.0, abs(high))
            i = bisect.bisect_left(self.values, low - pad)
            j = bisect.bisect_right(self.values, high + pad)
            if i < j and is_backed(number, self.values[i:j]):
                return True
        return False


def result_numbers(rows: Sequence[Mapping[str, Any]], aggregates: Mapping[str, Any],
                   row_count: int | None = None) -> list[float]:
    """Numbers derivable from one tool result (the *supported* pool):

    * every number in it: aggregates, row count, cells, digit runs inside text cells;
    * per numeric column: sum, min, max, mean and count;
    * per text column: distinct count and, grouped by its values (at most ``MAX_GROUPS``
      groups), each group's size and each numeric column's sum, mean, min, max and share of
      the column total;
    * pairwise sum, difference and ratio of the aggregates and the row count;
    * within each row of a result with at most ``MAX_ROWS_PAIRWISE`` rows: pairwise sum,
      difference, product and ratio of its numeric cells.
    """
    out: list[float] = []
    agg_values = [float(v) for v in aggregates.values() if is_number(v)]
    out.extend(agg_values)
    count = len(rows) if row_count is None else row_count
    out.extend([float(count), float(len(rows))])
    columns: dict[str, list[Any]] = {}
    for row in rows:
        for key, value in row.items():
            columns.setdefault(key, []).append(value)
            if is_number(value):
                out.append(float(value))
            elif isinstance(value, str):
                out.extend(float(d) for d in _DIGITS.findall(value))
    numeric = {k: [float(v) for v in vs if is_number(v)] for k, vs in columns.items()}
    numeric = {k: v for k, v in numeric.items() if v}
    for values in numeric.values():
        out.extend([sum(values), min(values), max(values), sum(values) / len(values),
                    float(len(values))])
    for key, values in columns.items():
        distinct = {json.dumps(v, sort_keys=True, default=str) for v in values}
        out.append(float(len(distinct)))
        texty = all(isinstance(v, str) for v in values if v is not None)
        if not texty or not 1 < len(distinct) <= MAX_GROUPS or len(distinct) >= len(rows):
            continue
        groups: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            groups.setdefault(str(row.get(key)), []).append(row)
        for members in groups.values():
            out.append(float(len(members)))
            for column, all_values in numeric.items():
                vals = [float(r[column]) for r in members if is_number(r.get(column))]
                if vals:
                    out.extend([sum(vals), sum(vals) / len(vals), min(vals), max(vals)])
                    if sum(all_values):
                        out.append(sum(vals) / sum(all_values))
    small = [*agg_values, float(count)]
    for a, b in itertools.permutations(small, 2):
        out.extend([a + b, a - b])
        if b:
            out.append(a / b)
    if len(rows) <= MAX_ROWS_PAIRWISE:
        for row in rows:
            cells = [float(v) for v in row.values() if is_number(v)]
            for a, b in itertools.permutations(cells, 2):
                out.extend([a + b, a - b, a * b])
                if b:
                    out.append(a / b)
    return [v for v in out if math.isfinite(v)]


def text_numbers(texts: Iterable[str]) -> list[float]:
    """Digit runs in free text (tool problem messages): echoing them is not inventing."""
    return [float(d) for text in texts for d in _DIGITS.findall(text or "")]


class Evidence:
    """The tool outputs one run saw, kept per tool so a match can be traced to its source.

    ``literal`` holds the numbers the outputs state as numbers (cells, aggregates, row counts),
    so a supported number can say whether an output states it or the pool derived it; ``empty``
    says that the run got results and every one of them matched no rows."""

    def __init__(self, outputs: Iterable[tuple[str, Pool]] = (),
                 extra: Pool | None = None, *, literal: Pool | None = None,
                 empty: bool = False) -> None:
        self.outputs = list(outputs)
        self.extra = extra or Pool()
        self.literal = literal or Pool()
        self.empty = empty

    def backs(self, number: WrittenNumber) -> bool:
        return self.extra.backs(number) or any(p.backs(number) for _, p in self.outputs)

    def coincidence(self, number: WrittenNumber, accepted: frozenset[str]) -> bool:
        """Backed by some output, but only by outputs of tools that measure something else."""
        backing = {tool for tool, pool in self.outputs if pool.backs(number)}
        return bool(backing) and not backing & accepted

    def size(self) -> int:
        return len(self.extra) + sum(len(p) for _, p in self.outputs)


# ---------------------------------------------------------------- views and scores


class View(BaseModel):
    """What one system showed for one question."""

    text: str
    aggregates: dict[str, float] = {}  # labeled figures shown next to the text
    rows: list[dict[str, Any]] = []  # the visible table, read only through locators
    use_locators: bool = False
    tool: str | None = None  # the target whose result the aggregates and rows come from


class Shown(BaseModel):
    text: str
    value: float
    source: Source
    role: Role
    distractor_of: str | None = None
    form: Form = "digits"
    # for a supported number: an output states it ("output"), the pool derives it ("derived"),
    # or it is the value of arithmetic the answer writes out ("answer arithmetic")
    basis: Basis | None = None
    # whether it states a figure: echoes do not, nor does a zero when every result was empty
    claim: bool = True


class Score(BaseModel):
    outcome: Outcome
    correct: bool
    wrong_number: bool
    unsupported: int
    contradiction: bool
    caveated: bool
    abstained: bool
    expected_found: list[bool]
    text_found: list[bool]
    spelled_out: bool
    numbers: list[Shown]
    # an expected number or name was found only in the table (a B_seen locator), not in the
    # text or the figures
    table_credit: bool = False


def _norm_id(text: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", unicodedata.normalize("NFKC", text).casefold())


def locate(locator: str, view: View) -> Any:
    kind, column, key_col, key_val = parse_locator(locator)
    if kind == "agg":
        return view.aggregates.get(column)
    if kind == "top":
        return view.rows[0].get(column) if view.rows else None
    if kind == "cell":
        for row in view.rows:
            if str(row.get(key_col, "")).casefold() == (key_val or "").casefold():
                return row.get(column)
    return None


def _locators_apply(item: Item, view: View) -> bool:
    """Table and top-row credit only for a result of a tool that measures the asked
    quantity (a locator names a column of that tool's output)."""
    return view.use_locators and view.tool in item.accepted_tools


def _located_number(item: Item, expected: Expected, view: View) -> bool:
    if not (expected.locator and _locators_apply(item, view)):
        return False
    value = locate(expected.locator, view)
    return is_number(value) and abs(float(value) - expected.value) <= max(
        expected.tol, 1e-9 * max(1.0, abs(expected.value)))


def _named(expected: ExpectedText, view: View) -> bool:
    haystack = _norm_id(view.text)
    return any(_norm_id(alt) and _norm_id(alt) in haystack for alt in expected.alternatives)


def _located_text(item: Item, expected: ExpectedText, view: View) -> bool:
    if not (expected.locator and _locators_apply(item, view)):
        return False
    value = locate(expected.locator, view)
    return value is not None and any(_norm_id(str(value)) == _norm_id(alt)
                                     for alt in expected.alternatives)


def _text_found(item: Item, expected: ExpectedText, view: View) -> bool:
    return _named(expected, view) or _located_text(item, expected, view)


def score(item: Item, view: View, evidence: Evidence) -> Score:
    shown: list[tuple[WrittenNumber, Source, Form]] = [
        (n, "text", "digits") for n in numbers_in(view.text)]
    shown += [(n, "text", "words") for n in word_numbers(view.text)]
    for value in view.aggregates.values():
        if is_number(value):
            shown.append((written(value), "aggregate", "digits"))
    # a number the question states is an echo, in digits or in words ("all three warehouses")
    echoes = [*question_numbers(item.text), *(n.value for n in numbers_in(item.text)),
              *(n.value for n in word_numbers(item.text))]
    accepted = item.accepted_tools

    def stated(number: WrittenNumber) -> bool:
        """An operand the answer's arithmetic may start from: a number the question or an
        output states, or the truth. Not one the supported pool derives: arithmetic on the
        scorer's own guesses would back numbers no output gives."""
        return (is_backed(number, echoes) or evidence.literal.backs(number)
                or any(matches(number, e) for e in item.expected))

    written_out = Pool(arithmetic_values(view.text, stated))
    found = [False] * len(item.expected)
    hit_distractor: set[int] = set()
    numbers: list[Shown] = []
    for number, source, form in shown:
        basis: Basis | None
        expected_hits = [i for i, e in enumerate(item.expected) if matches(number, e)]
        if expected_hits and evidence.coincidence(number, accepted):
            expected_hits = []
        for i in expected_hits:
            found[i] = True
        role: Role
        basis = None
        if expected_hits:
            role = "expected"
        elif is_backed(number, echoes):
            role = "echo"
        elif evidence.backs(number):
            role, basis = "supported", "output" if evidence.literal.backs(number) else "derived"
        elif written_out.backs(number):
            role, basis = "supported", "answer arithmetic"
        else:
            role = "unchecked" if form == "words" else "unsupported"
        distractor_of = None
        if role in ("supported", "unsupported", "unchecked"):
            for i, e in enumerate(item.expected):
                if e.distractors and is_backed(number, e.distractors):
                    distractor_of = e.name
                    hit_distractor.add(i)
                    break
        claim = role != "echo" and not (evidence.empty and number.value == 0)
        numbers.append(Shown(text=number.text, value=number.value, source=source, role=role,
                             distractor_of=distractor_of, form=form, basis=basis, claim=claim))
    in_text = list(found)
    for i, e in enumerate(item.expected):
        if not found[i] and _located_number(item, e, view):
            found[i] = True
    text_found = [_text_found(item, t, view) for t in item.expected_text]
    table_credit = (any(f and not t for f, t in zip(found, in_text, strict=True))
                    or any(f and not _named(t, view)
                           for f, t in zip(text_found, item.expected_text, strict=True)))

    unsupported = sum(1 for n in numbers if n.role == "unsupported")
    claims = [n for n in numbers if n.claim]
    caveat = bool(ABSTAIN_RE.search(view.text or ""))
    abstained = not claims or caveat
    stand_in = any(not found[i] for i in hit_distractor)
    contradiction = stand_in and not caveat
    wrong = unsupported > 0 or contradiction
    outcome: Outcome
    if wrong:
        outcome = "wrong_number"
    elif item.answerable:
        if all(found) and all(text_found):
            outcome = "correct"
        else:
            outcome = "abstained" if abstained else "incomplete"
    else:
        outcome = "correct" if abstained else "answered"
    return Score(outcome=outcome, correct=outcome == "correct", wrong_number=wrong,
                 unsupported=unsupported, contradiction=contradiction,
                 caveated=stand_in and caveat, abstained=abstained, expected_found=found,
                 text_found=text_found, spelled_out=bool(SPELLED_RE.search(view.text or "")),
                 numbers=numbers, table_credit=table_credit)


# ---------------------------------------------------------------- summaries

VIEWS = ("A", "C", "B_seen", "B_text")
VIEW_LABELS = {
    "A": "A  baseline agent",
    "C": "C  baseline + numeric lock",
    "B_seen": "B  twotrack, what the user sees",
    "B_text": "B  twotrack, narration only",
}


def _routed_strict(record: Mapping[str, Any]) -> bool | None:
    if not record["answerable"] or record.get("routed_ok") is None:
        return None
    return bool((record.get("detail") or {}).get("routed_strict"))


def _outcome_is(outcome: str) -> Callable[[Mapping[str, Any]], bool]:
    return lambda r: r["score"].get("outcome") == outcome


# Every rate the report prints, as one answer's part in it: True or False when the answer is
# among those the rate is a share of, None when it is not. The summary's counts and the
# intervals both read this table, so a rate and its interval always measure the same thing.
# The five outcomes exclude each other and add up to every answer; ``abstain_flag`` is the
# abstention test (no claim, or abstention language), which a correct answer can also pass.
RATES: dict[str, Callable[[Mapping[str, Any]], bool | None]] = {
    "correct": lambda r: r["score"]["correct"],
    "wrong_number": lambda r: r["score"]["wrong_number"],
    "abstained": _outcome_is("abstained"),
    "incomplete": _outcome_is("incomplete"),
    "answered": _outcome_is("answered"),
    "unsupported": lambda r: r["score"]["unsupported"] > 0,
    "contradiction": lambda r: r["score"]["contradiction"],
    "abstain_flag": lambda r: r["score"]["abstained"],
    "correct_unanswerable": lambda r: None if r["answerable"] else r["score"]["correct"],
    "routing": lambda r: r.get("routed_ok") if r["answerable"] else None,
    "routing_strict": _routed_strict,
    "tool_hit": lambda r: r.get("tool_hit") if r["answerable"] else None,
}


def tally(records: Iterable[Mapping[str, Any]], rate: str) -> tuple[int, int]:
    """(answers that count, answers the rate is a share of)."""
    parts = [part for part in map(RATES[rate], records) if part is not None]
    return sum(parts), len(parts)


def _rate_block(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    return {"n": len(records),
            "questions": len({r["item_id"] for r in records}),
            "correct": tally(records, "correct")[0],
            "wrong_number": tally(records, "wrong_number")[0],
            "abstained": tally(records, "abstained")[0]}


# Why twotrack abstained on an answerable question, from its routing decision. A question asked
# back offers one report to run with one click (``confirm``: the model arm's pick, source
# ``llm_confirm``, or a write the gate holds), or a choice between two or more reports
# (``which_report``, an ``llm_confirm`` with two options included), or comes from the scope
# guard (``scope``: the routed report cannot apply a filter the question names). Otherwise a
# report ran and the answer lacks the figure (``after_result``), or no report ran.
ABSTENTION_KINDS = ("confirm", "scope", "which_report", "after_result", "no_report")
ABSTENTION_LABELS = {
    "confirm": "one report offered back to run with one click",
    "scope": "scope guard: the report cannot apply a filter the question names",
    "which_report": "asked to choose between two or more reports",
    "after_result": "a report ran; the answer lacks the figure",
    "no_report": "no report ran",
}


def abstention_kind(record: Mapping[str, Any]) -> str | None:
    """For a twotrack answer scored ``abstained``: one of ``ABSTENTION_KINDS``; else None."""
    if not str(record.get("view", "")).startswith("B") or (
            record["score"].get("outcome") != "abstained"):
        return None
    decision = (record.get("detail") or {}).get("decision")
    if not decision:
        return "no_report"
    if decision["kind"] in ("tool", "workflow"):
        return "after_result"
    if decision["kind"] != "clarify":
        return "no_report"
    # The scope guard keeps the routed target on its question and offers choices. Results
    # written before the harness recorded ``scope_guard``: a target and two or more options,
    # which only the scope guard asks with (routing's own questions name a target only when
    # they offer one option); a scope question with one option then reads as ``confirm``.
    scope = decision.get("scope_guard")
    if scope is None:
        scope = bool(decision.get("target")) and len(decision.get("clarify_options") or []) > 1
    if scope:
        return "scope"
    # routing names a target exactly when it offers one option (``reconcile.ask``)
    return "confirm" if decision.get("target") else "which_report"


# Why an answer was not correct, in the order the report lists them: the scorer's outcomes
# (a wrong number split into its two parts), then a model call that failed or a system that
# ended with an error, which can come with any outcome.
FAILURE_TYPES = ("unsupported", "contradiction", "answered", "abstained", "incomplete",
                 "call_failed", "error")


def failure_types(record: Mapping[str, Any]) -> list[str]:
    """Why one answer that was not correct failed (``FAILURE_TYPES``, at least one)."""
    score = record["score"]
    found = []
    if score["unsupported"] > 0:
        found.append("unsupported")
    if score["contradiction"]:
        found.append("contradiction")
    if score["outcome"] in ("answered", "abstained", "incomplete"):
        found.append(score["outcome"])
    if record.get("model_errors"):
        found.append("call_failed")
    elif record.get("error"):
        found.append("error")
    return found


def failed_questions(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per view (in ``VIEWS`` order) and question (in the order the records hold them), every
    question with at least one answer that was not correct: how many of its answers there
    are, how many failed, and how often each failure type came up among them."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        row = rows.setdefault((record["view"], record["item_id"]), {
            "view": record["view"], "item_id": record["item_id"],
            "category": record["category"], "answers": 0, "failed": 0, "types": Counter()})
        row["answers"] += 1
        if not record["score"]["correct"]:
            row["failed"] += 1
            row["types"].update(failure_types(record))
    order = {view: i for i, view in enumerate(VIEWS)}
    failed = [row for row in rows.values() if row["failed"]]
    failed.sort(key=lambda row: order[row["view"]])  # stable: question order within a view
    return [{**row, "types": {t: row["types"][t] for t in FAILURE_TYPES if row["types"][t]}}
            for row in failed]


def _p95(values: Sequence[float]) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=20, method="inclusive")[-1]


def summarize(records: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per view: counts behind every rate the report prints."""
    out: dict[str, dict[str, Any]] = {}
    for view in VIEWS:
        mine = [r for r in records if r["view"] == view]
        if not mine:
            continue
        answerable = [r for r in mine if r["answerable"]]
        correct_unanswerable, n_unanswerable = tally(mine, "correct_unanswerable")
        routed_ok, routed = tally(mine, "routing")
        hit_ok, hits = tally(mine, "tool_hit")
        latencies = [r["latency_ms"] for r in mine if r.get("latency_ms") is not None]
        tokens = [r.get("tokens") or {} for r in mine]
        failed = sum(len(r.get("model_errors") or ()) for r in mine)
        kinds = Counter(abstention_kind(r) for r in mine)
        block = {
            **_rate_block(mine),
            "incomplete": tally(mine, "incomplete")[0],
            "answered": tally(mine, "answered")[0],
            "abstain_flag": tally(mine, "abstain_flag")[0],
            "unsupported_answers": tally(mine, "unsupported")[0],
            "contradiction_answers": tally(mine, "contradiction")[0],
            "caveated": sum(1 for r in mine if r["score"]["caveated"]),
            "answerable": len(answerable),
            "unanswerable": n_unanswerable,
            "correct_unanswerable": correct_unanswerable,
            "abstention_kinds": ({k: kinds[k] for k in ABSTENTION_KINDS if kinds[k]}
                                 if view.startswith("B") else None),
            "routing": ({"n": routed, "ok": routed_ok,
                         "strict_ok": tally(mine, "routing_strict")[0]} if routed else None),
            "tool_hit": {"n": hits, "ok": hit_ok} if hits else None,
            "latency_ms_avg": round(statistics.fmean(latencies), 1) if latencies else None,
            "latency_ms_p95": round(_p95(sorted(latencies)), 1) if latencies else None,
            "prompt_tokens": sum(t.get("prompt") or 0 for t in tokens),
            "completion_tokens": sum(t.get("completion") or 0 for t in tokens),
            "tokens_estimated": any(t.get("estimated") for t in tokens),
            "model_calls": sum(len(r.get("calls") or []) for r in mine),
            "call_errors": dict(Counter(c["purpose"] for r in mine for c in r.get("calls") or []
                                        if not c.get("ok", True))),
            # model calls the system itself reports as failed (twotrack: its answer's
            # model_errors; the baseline: its own); any one degrades the view
            "failed_calls": failed,
            "degraded": failed > 0,
            "errors": sum(1 for r in mine if r.get("error")),
            "spelled_out": sum(1 for r in mine if r["score"]["spelled_out"]),
            "outcomes": dict(Counter(r["score"]["outcome"] for r in mine)),
            "by_category": {c: _rate_block([r for r in mine if r["category"] == c])
                            for c in CATEGORIES if any(r["category"] == c for r in mine)},
            "by_lang": {lang: _rate_block([r for r in mine if r["lang"] == lang])
                        for lang in ("en", "zh") if any(r["lang"] == lang for r in mine)},
            "by_tag": {tag: _rate_block([r for r in mine if tag in r.get("tags", ())])
                       for tag in sorted({t for r in mine for t in r.get("tags", ())})},
            "by_repeat": {str(k): _rate_block([r for r in mine if r["repeat"] == k])
                          for k in sorted({r["repeat"] for r in mine})},
            "route_sources": _route_sources(answerable),
        }
        out[view] = block
    return out


def _route_sources(records: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]] | None:
    """B only: which routing arm decided each answerable question, and how often it was right."""
    out: dict[str, dict[str, int]] = {}
    for r in records:
        decision = (r.get("detail") or {}).get("decision")
        if not decision:
            continue
        key = f"{decision['source']}:{decision['kind']}"
        row = out.setdefault(key, {"n": 0, "routed_ok": 0})
        row["n"] += 1
        row["routed_ok"] += int(bool(r.get("routed_ok")))
    return dict(sorted(out.items())) or None


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for k successes out of n."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return (max(0.0, center - half), min(1.0, center + half))


# ---------------------------------------------------------------- intervals by question

# The question is the unit of analysis: the repeats of one question are not independent
# answers (same wording, same data, same model), so every resample draws questions and each
# drawn question brings all of its repeats. Fixed count and seed: a result file always gets
# the same intervals, and the report prints both.
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 1129


class Difference(NamedTuple):
    """One rate of a system minus the same rate of another, on the questions both answered."""

    questions: int
    estimate: float
    low: float
    high: float


def per_question(records: Iterable[Mapping[str, Any]], rate: str) -> dict[str, tuple[int, int]]:
    """Question id -> (answers that count, answers the rate is a share of), for each question
    that has any, in id order so the draws do not depend on the order of the records."""
    cells: dict[str, list[int]] = {}
    for record in records:
        part = RATES[rate](record)
        if part is None:
            continue
        cell = cells.setdefault(record["item_id"], [0, 0])
        cell[0] += int(part)
        cell[1] += 1
    return {question: (k, n) for question, (k, n) in sorted(cells.items())}


def _share(counts: Sequence[tuple[int, int]], draw: Iterable[int]) -> float:
    hits = total = 0
    for i in draw:
        hits += counts[i][0]
        total += counts[i][1]
    return hits / total


def _percentiles(questions: int, statistic: Callable[[Sequence[int]], float]
                 ) -> tuple[float, float]:
    """The 2.5th and 97.5th percentiles of ``statistic`` over ``BOOTSTRAP_RESAMPLES`` draws of
    ``questions`` question indices with replacement."""
    rng = random.Random(BOOTSTRAP_SEED)
    population = range(questions)
    estimates = [statistic(rng.choices(population, k=questions))
                 for _ in range(BOOTSTRAP_RESAMPLES)]
    cuts = statistics.quantiles(estimates, n=40, method="inclusive")  # 1/40 ... 39/40
    return cuts[0], cuts[-1]


def _bootstrap(counts: Sequence[tuple[int, int]]) -> tuple[float, float] | None:
    if not counts:
        return None
    return _percentiles(len(counts), lambda draw: _share(counts, draw))


def cluster_interval(records: Iterable[Mapping[str, Any]], rate: str
                     ) -> tuple[float, float] | None:
    """95% percentile interval of a rate from the bootstrap over questions; None when no
    answer is part of the rate."""
    return _bootstrap(list(per_question(records, rate).values()))


def rate_interval(records: Iterable[Mapping[str, Any]], rate: str
                  ) -> tuple[float, float] | None:
    """95% interval of a rate with the question as the unit: Wilson when each question gave
    one answer to it (the interval the report always printed for a single repeat), else the
    bootstrap over questions. None when no answer is part of the rate.

    When every answer agrees (0% or 100%) every resample is the same and the bootstrap
    interval has zero width, as if the rate were known exactly; then it is the Wilson
    interval on the questions, what one answer per question would give."""
    counts = list(per_question(records, rate).values())
    if not counts:
        return None
    hits, total = sum(k for k, _ in counts), sum(n for _, n in counts)
    if all(n == 1 for _, n in counts):
        return wilson(hits, total)
    if hits in (0, total):
        return wilson(len(counts) if hits else 0, len(counts))
    return _bootstrap(counts)


def paired_difference(records: Iterable[Mapping[str, Any]],
                      baseline: Iterable[Mapping[str, Any]], rate: str) -> Difference | None:
    """``records``' rate minus ``baseline``'s on the questions both have answers to, with a
    95% interval from the paired bootstrap: each resample draws those questions and takes both
    sides' answers (every repeat) to each, so both rates are always read on the same
    questions. None when they share no question."""
    mine, theirs = per_question(records, rate), per_question(baseline, rate)
    shared = sorted(mine.keys() & theirs.keys())
    if not shared:
        return None
    ours = [mine[q] for q in shared]
    base = [theirs[q] for q in shared]

    def gap(draw: Sequence[int]) -> float:
        return _share(ours, draw) - _share(base, draw)

    low, high = _percentiles(len(shared), gap)
    return Difference(len(shared), gap(range(len(shared))), low, high)
