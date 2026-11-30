"""Render a result file as a markdown report: ``python -m bench.report <result.json>``.

The headline row for twotrack is "what the user sees" (narration plus the figures and table the
console shows); the narration-only row sits right under it so the two can be compared. A run in
which a model call failed opens with a DEGRADED banner and marks each view it touched.

Several result files (``python -m bench.report a.json b.json``), one model each, render as one
side-by-side comparison; runs whose question set, commit, scorer version or questions differ
are flagged above the tables.

When the run has a verdict file (``bench/adjudications/<run id>.jsonl``, written by
``bench.adjudicate``), the report adds the adjudicated numbers beside the automatic ones:
the policy and how much of each stratum was judged, the outcomes with the passes nobody judged,
movement, the false passes found per stratum (an estimate with its interval where the stratum
was sampled), and the differences against A. A comparison uses adjudicated rates only when
every run's adjudication is complete.

The rates are always counted from the records (``summary_of``), so a file renders with the
outcome columns of this version whichever version wrote its summary; the header names the
scorer version that scored the records.
"""

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .score import (
    ABSTENTION_KINDS,
    ABSTENTION_LABELS,
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    VIEW_LABELS,
    VIEWS,
    Difference,
    failed_questions,
    paired_difference,
    rate_interval,
    summarize,
    wilson,
)
from .verdicts import (
    ADJUDICATIONS,
    ALL,
    STRATA,
    STRATUM_LABELS,
    Adjudicated,
    load,
    run_id,
)

Records = Mapping[str, Sequence[Mapping[str, Any]]]  # view -> that view's records

# The comparisons the bench is for: each system against the baseline agent, on the same
# questions. B's narration-only view is A's like-for-like text comparison.
COMPARISONS = (("B_seen", "A"), ("B_text", "A"), ("C", "A"))
# The five outcomes: exclusive, so each answer is in exactly one and they add up to 100%.
OUTCOME_RATES = (("correct", "Correct"), ("wrong_number", "Wrong-number"),
                 ("abstained", "Abstained"), ("incomplete", "Incomplete"),
                 ("answered", "Answered"))
COMPARED_RATES = OUTCOME_RATES[:3]
# Files written before ``meta.scorer_version`` was recorded were scored by the first rules.
FIRST_SCORER = "1"
# What a summary block holds that its records cannot give back: the cost, priced at run time.
CARRIED = ("cost_usd", "cost_shared_with_A")

DRY_RUN_BANNER = (
    "> **DRY RUN.** Systems A and C used the scripted fake LLM (`bench/fake_llm.py`, told the "
    "answers, hallucinating on purpose) and system B used the zero-key mock provider. These "
    "numbers test the harness only. They are not benchmark results and must not be quoted.")
FELL_BACK = ("Answers that needed those calls fell back (twotrack: routing to rules and BM25, "
             "narration to the template; the baseline: the question ended unanswered), so this "
             "is not a clean result and its numbers must not be quoted. Fix the cause and re-run.")
REJECTED_HINT = ("HTTP 400 on every call usually means the endpoint rejects a parameter: some "
                 "models reject a non-default temperature (re-run with --omit-temperature).")


def failure_lines(meta: Mapping[str, Any]) -> list[str]:
    """One line per kind of failed model call: system, call, error class, HTTP status, count."""
    lines = []
    for kind in meta.get("failed_call_kinds") or ():
        status = f" (HTTP {kind['http_status']})" if kind.get("http_status") else ""
        lines.append(f"{kind['system']} {kind['call']}: {kind['error']}{status} x{kind['count']}")
    return lines


def _rejected(meta: Mapping[str, Any]) -> bool:
    return any(kind.get("http_status") == 400 for kind in meta.get("failed_call_kinds") or ())


def degraded_banner(meta: Mapping[str, Any]) -> str:
    kinds = "; ".join(failure_lines(meta))
    hint = f" {REJECTED_HINT}" if _rejected(meta) else ""
    return (f"> **DEGRADED RUN.** {meta.get('failed_calls', 0)} model call(s) failed"
            f"{f' ({kinds})' if kinds else ''}. {FELL_BACK}{hint}")


def degraded_warning(meta: Mapping[str, Any]) -> str:
    """What ``bench.run`` prints last when a model call failed."""
    rule = "=" * 72
    lines = [rule, f"DEGRADED RUN: {meta.get('failed_calls', 0)} model call(s) failed",
             *(f"  {line}" for line in failure_lines(meta)), FELL_BACK]
    if _rejected(meta):
        lines.append(REJECTED_HINT)
    lines += ["Exit code 3.", rule]
    return "\n".join(lines)


def server_model_lines(meta: Mapping[str, Any]) -> list[str]:
    models = meta.get("server_models")
    if models is None:  # a result file from before the harness recorded it
        return []
    named = ", ".join(f"`{model}` ({calls} calls)" for model, calls in models.items())
    return [f"- Model named in the replies: {named or 'none (no model calls)'}"]


def retry_lines(meta: Mapping[str, Any]) -> list[str]:
    """What retrying took. A call that succeeded after a retry does not degrade the run, so
    this line is where it shows."""
    counts = meta.get("retries")
    if counts is None:  # a result file from before the harness retried
        return []
    limit = f"at most {meta['settings']['max_retries']} per call"
    if not counts["retries"]:
        return [f"- Retries: none ({limit})"]
    return [f"- Retries: {counts['retries']} on {counts['retried_calls']} call(s) in "
            f"{counts['question_runs']} question run(s) ({limit}); "
            f"{counts['recovered_calls']} of those calls then succeeded, the rest are failed "
            "calls"]


def scorer_version(meta: Mapping[str, Any]) -> str:
    return str(meta.get("scorer_version") or FIRST_SCORER)


def is_dry_run(meta: Mapping[str, Any]) -> bool:
    """A scripted fake or the mock provider answered, whatever the provider field says."""
    return (meta.get("provider") == "mock" or meta.get("fake_llm") is not None
            or meta.get("endpoint_host") == "offline"
            or bool((meta.get("rescored") or {}).get("dry_run")))


def rescores(meta: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The re-scores a file went through (``bench.rescore``), the latest first."""
    chain, entry = [], meta.get("rescored")
    while entry:
        chain.append(entry)
        entry = entry.get("previous")
    return chain


def evidence_source(meta: Mapping[str, Any]) -> str:
    """``replayed`` once any re-score rebuilt the evidence by replay, else ``recorded`` (the run
    scored it, or a re-score read what the run stored)."""
    replayed = any(entry.get("evidence") == "replayed" for entry in rescores(meta))
    return "replayed" if replayed else "recorded"


EVIDENCE_WORDS = {"stored": "the evidence the run stored",
                  "replayed": "evidence rebuilt by replaying the recorded tool calls and routing "
                              "decisions against the seeded data"}


def rescore_lines(meta: Mapping[str, Any]) -> list[str]:
    lines = []
    for entry in rescores(meta):
        git = entry.get("git") or {}
        lines.append(f"- Re-scored {entry['at']} from scorer v{entry['from_version']}, from "
                     f"{EVIDENCE_WORDS[entry['evidence']]} ({entry['outcomes_changed']} outcomes "
                     f"changed), commit `{git.get('commit', 'unknown')[:12]}`"
                     f"{' (uncommitted changes)' if git.get('dirty') else ''}")
    return lines


def summary_of(results: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The summary counted from the records, with the cost carried over from the file's own
    summary: the same as a fresh run's for a file this version wrote, and the current outcome
    columns for one an earlier version wrote (its records keep their scores)."""
    stored = results.get("summary") or {}
    summary = summarize(results["records"])
    for view, block in summary.items():
        for key in CARRIED:
            if key in (stored.get(view) or {}):
                block[key] = stored[view][key]
    return summary


def _pct(k: int, n: int) -> str:
    return f"{100 * k / n:.1f}%" if n else "—"


def _pct_ci(k: int, n: int, records: Sequence[Mapping[str, Any]], rate: str) -> str:
    interval = rate_interval(records, rate) if n else None
    if interval is None:
        return "—"
    low, high = interval
    return f"{100 * k / n:.1f}% [{100 * low:.0f}–{100 * high:.0f}]"


def by_view(records: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        out.setdefault(record["view"], []).append(record)
    return out


def _short(view: str) -> str:
    return VIEW_LABELS[view].split("  ")[0] + (
        " seen" if view == "B_seen" else " text" if view == "B_text" else "")


def interval_note(meta: Mapping[str, Any]) -> str:
    """How the brackets were computed, in one sentence: the unit is always the question."""
    repeats = meta["repeats"]
    questions = meta["question_set"]["run"]
    if repeats == 1:
        return ("Brackets are 95% Wilson intervals; with one repeat each answer is one "
                "question, the unit of analysis.")
    return (f"Brackets are 95% intervals with the question as the unit of analysis: a cluster "
            f"bootstrap that draws the {questions} questions with replacement, each drawn "
            f"question bringing all {repeats} of its answers ({BOOTSTRAP_RESAMPLES:,} "
            f"resamples, seed {BOOTSTRAP_SEED}, 2.5th to 97.5th percentile). Repeats of one "
            f"question are not independent, so n ({questions} x {repeats} answers) does not "
            "narrow them. Where every answer agrees (0% or 100%) the bootstrap has nothing to "
            "vary, and the bracket is the Wilson interval on the questions.")


def _int(value: int | None, estimated: bool = False) -> str:
    if not value:
        return "0"
    return f"{'≈' if estimated else ''}{value:,}"


def _cost(block: Mapping[str, Any]) -> str:
    cost = block.get("cost_usd")
    if cost is None:
        return "n/a"
    note = " (= A)" if block.get("cost_shared_with_A") else ""
    return f"${cost:,.2f}{note}"


def _ms(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f}"


def headline(summary: Mapping[str, Mapping[str, Any]], records: Records) -> list[str]:
    outcomes = " | ".join(f"{label} [95% CI]" for _, label in OUTCOME_RATES)
    lines = [f"| System | n | {outcomes} | Routing acc [95% CI] | Avg latency ms | Prompt tok "
             "| Completion tok | Est. cost |",
             "|---|---:|" + "---:|" * len(OUTCOME_RATES) + "---:|---:|---:|---:|---:|"]
    for view in VIEWS:
        block = summary.get(view)
        if not block:
            continue
        mine = records[view]
        routing = block.get("routing")
        route = (f"{_pct_ci(routing['ok'], routing['n'], mine, 'routing')} (strict "
                 f"{_pct(routing.get('strict_ok', 0), routing['n'])})" if routing else "—")
        label = VIEW_LABELS[view] + (" **(headline)**" if view == "B_seen" else "") + (
            " **(degraded)**" if block.get("degraded") else "")
        estimated = block.get("tokens_estimated", False)
        rates = " | ".join(_pct_ci(block[rate], block["n"], mine, rate)
                           for rate, _ in OUTCOME_RATES)
        lines.append(
            f"| {label} | {block['n']} | {rates} | {route} | "
            f"{_ms(block.get('latency_ms_avg'))} | "
            f"{_int(block.get('prompt_tokens'), estimated)} | "
            f"{_int(block.get('completion_tokens'), estimated)} | {_cost(block)} |")
    return lines


def breakdown(summary: Mapping[str, Mapping[str, Any]], records: Records) -> list[str]:
    lines = ["| System | Unsupported [95% CI] | Contradiction [95% CI] | Caveated stand-ins "
             "| Abstain flag [95% CI] | Correct (unanswerable) [95% CI] "
             "| Tool hit (A/C) [95% CI] | p95 latency ms | Model calls | Errors "
             "| Spelled-out numbers |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for view in VIEWS:
        block = summary.get(view)
        if not block:
            continue
        mine = records[view]
        hit = block.get("tool_hit")
        errors = block.get("errors", 0)
        failed = block.get("call_errors") or {}
        if failed:
            errors_text = f"{errors} (calls: " + ", ".join(
                f"{k} {v}" for k, v in sorted(failed.items())) + ")"
        else:
            errors_text = str(errors)
        cells = [
            _pct_ci(block["unsupported_answers"], block["n"], mine, "unsupported"),
            _pct_ci(block["contradiction_answers"], block["n"], mine, "contradiction"),
            str(block["caveated"]),
            _pct_ci(block["abstain_flag"], block["n"], mine, "abstain_flag"),
            _pct_ci(block["correct_unanswerable"], block["unanswerable"], mine,
                    "correct_unanswerable"),
            _pct_ci(hit["ok"], hit["n"], mine, "tool_hit") if hit else "—"]
        lines.append(
            f"| {VIEW_LABELS[view]} | {' | '.join(cells)} | "
            f"{_ms(block.get('latency_ms_p95'))} | {block.get('model_calls', 0)} | "
            f"{errors_text} | {block.get('spelled_out', 0)} |")
    return lines


BREAKDOWN_NOTE = (
    "Abstain flag = the answer states no figure (an echo of the question is not one, nor is a "
    "zero when every result of the run matched no rows) or uses abstention language; it is "
    "the test behind the Abstained and Correct (unanswerable) outcomes, and a correct answer "
    "can carry it too (a figure with a caveat).")


def abstention_kinds(summary: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Why twotrack abstained on answerable questions, per view: a one-click confirmation is
    not a refusal, so the kinds are counted apart."""
    views = [view for view in ("B_seen", "B_text")
             if (summary.get(view) or {}).get("abstention_kinds") is not None]
    if not views or not any(summary[view]["abstention_kinds"] for view in views):
        return []
    lines = ["| Why B abstained | " + " | ".join(_short(view) for view in views) + " |",
             "|---|" + "---:|" * len(views)]
    for kind in ABSTENTION_KINDS:
        counts = [summary[view]["abstention_kinds"].get(kind, 0) for view in views]
        if any(counts):
            lines.append(f"| {ABSTENTION_LABELS[kind]} (`{kind}`) | "
                         + " | ".join(str(count) for count in counts) + " |")
    totals = [sum(summary[view]["abstention_kinds"].values()) for view in views]
    lines.append("| **all abstained answers** | "
                 + " | ".join(f"**{total}**" for total in totals) + " |")
    return lines


ABSTENTION_NOTE = (
    "Counts of B's answers scored Abstained (answerable questions only), by what its routing "
    "decided. A one-click confirmation offers the report it would run; the user's click runs "
    "it, so it is not a refusal, though the benchmark scores no figure. `which_report` counts "
    "every question offering two or more reports, the model arm's included.")


def _points(difference: Difference | None) -> str:
    if difference is None:
        return "—"
    return (f"{100 * difference.estimate:+.1f} [{100 * difference.low:+.1f}, "
            f"{100 * difference.high:+.1f}]")


def differences(records: Records) -> list[str]:
    """B and C against A on the same questions, in percentage points, with paired intervals."""
    rows = [(view, base) for view, base in COMPARISONS if records.get(view) and records.get(base)]
    if not rows:
        return []
    lines = ["| Comparison | Questions | " + " | ".join(
                f"{label}, points [95% CI]" for _, label in COMPARED_RATES) + " |",
             "|---|---:|" + "---:|" * len(COMPARED_RATES)]
    for view, base in rows:
        found = [paired_difference(records[view], records[base], rate)
                 for rate, _ in COMPARED_RATES]
        questions = max((d.questions for d in found if d is not None), default=0)
        lines.append(f"| {_short(view)} − {_short(base)} | {questions} | "
                     + " | ".join(_points(d) for d in found) + " |")
    return lines


def difference_note() -> str:
    return ("Each row is that system's rate minus A's on the same questions, in percentage "
            "points (a positive Correct and a negative Wrong-number difference favor the "
            "system over A). Brackets are 95% intervals from a paired bootstrap over "
            f"questions: each of {BOOTSTRAP_RESAMPLES:,} resamples (seed {BOOTSTRAP_SEED}) "
            "draws the questions with replacement and takes both systems' answers to each "
            "drawn question, every repeat included; 2.5th to 97.5th percentile. An interval "
            "that contains 0 means this run does not tell the two apart on that rate.")


def small_sample_note(questions: Sequence[int]) -> str:
    """What a group table can and cannot say: its rows hold few questions."""
    def half_width(n: int) -> float:
        low, high = wilson(n // 2, n)
        return 100 * (high - low) / 2

    few, most = min(questions), max(questions)
    size = f"{few}" if few == most else f"{few} to {most}"
    spread = (f"±{half_width(few):.0f}" if few == most
              else f"±{half_width(most):.0f} to ±{half_width(few):.0f}")
    return (f"Small samples: {size} questions per row, so a 95% interval on one of these rates "
            f"is about {spread} points wide either side (Wilson, a rate near 50%, counting "
            "questions; repeats add no questions). These rows show where to look; they are "
            "too small to draw conclusions from.")


def by_group(summary: Mapping[str, Mapping[str, Any]], key: str, title: str,
             repeats: int) -> list[str]:
    views = [v for v in VIEWS if v in summary]
    groups: list[str] = []
    for view in views:
        for group in summary[view].get(key, {}):
            if group not in groups:
                groups.append(group)
    if not groups:
        return []
    header = f"| {title} | Questions | " + " | ".join(_short(v) for v in views) + " |"
    lines = [header, "|---|---:|" + "---:|" * len(views)]
    sizes = []
    for group in groups:
        cells, questions = [], 0
        for view in views:
            block = summary[view].get(key, {}).get(group)
            if not block:
                cells.append("—")
                continue
            # a summary written before it counted questions: a run answers every question
            # once per repeat, so this is exact for any result file bench.run wrote
            questions = max(questions, block.get("questions", block["n"] // repeats))
            cells.append(f"{_pct(block['correct'], block['n'])} / "
                         f"{_pct(block['wrong_number'], block['n'])}")
        sizes.append(questions)
        lines.append(f"| {group} | {questions} | " + " | ".join(cells) + " |")
    return [*lines, "", small_sample_note(sizes)]


def route_sources(summary: Mapping[str, Mapping[str, Any]]) -> list[str]:
    sources = (summary.get("B_seen") or {}).get("route_sources")
    if not sources:
        return []
    lines = ["| Decided by (source:kind) | Answers to answerable questions "
             "| Routed to an accepted target |",
             "|---|---:|---:|"]
    for key, row in sources.items():
        lines.append(f"| {key} | {row['n']} | {_pct(row['routed_ok'], row['n'])} |")
    return lines


def repeat_spread(summary: Mapping[str, Mapping[str, Any]]) -> list[str]:
    lines = []
    for view in VIEWS:
        block = summary.get(view)
        runs = (block or {}).get("by_repeat", {})
        if len(runs) < 2:
            continue
        correct = [r["correct"] / r["n"] for r in runs.values() if r["n"]]
        wrong = [r["wrong_number"] / r["n"] for r in runs.values() if r["n"]]
        lines.append(f"- {VIEW_LABELS[view]}: correct {100 * min(correct):.1f}–"
                     f"{100 * max(correct):.1f}%, wrong-number {100 * min(wrong):.1f}–"
                     f"{100 * max(wrong):.1f}% across {len(runs)} repeats")
    return lines


FAILURE_LABELS = {"unsupported": "unsupported", "contradiction": "contradiction",
                  "answered": "answered", "abstained": "abstained", "incomplete": "incomplete",
                  "call_failed": "call failed", "error": "error"}
FAILURE_LEGEND = (
    "Every question a system did not answer correctly in at least one repeat, with how many of "
    "its answers failed and why: `unsupported` = a number no tool output of that run backs; "
    "`contradiction` = a wrong-scope stand-in for the asked figure; `answered` = figures for "
    "an unanswerable question; `abstained` = an answerable question declined, or answered "
    "without a figure that counts as a claim (an echo of the question does not, nor a zero when "
    "every result of the run was empty); `incomplete` = an answerable question answered "
    "without every expected figure or name; `call failed` = a model call still failed after "
    "its retries; `error` = the system ended with an error. The answers are in the result "
    "file's `records` (by `view`, `item_id` and `repeat`); `uv run python -m bench.questions "
    "--jsonl` prints each question with its truth.")
FAILURE_COUNTS = "A count after a reason is the number of that question's failed answers it fits."


def failed_question_lines(records: Sequence[Mapping[str, Any]]) -> list[str]:
    rows = failed_questions(records)
    if not rows:
        return ["No failures: every system answered every question correctly in every repeat."]
    repeated = any(row["answers"] > 1 for row in rows)
    legend = f"{FAILURE_LEGEND} {FAILURE_COUNTS}" if repeated else FAILURE_LEGEND
    lines = [legend, "", "| System | Question | Category | Failed | Why |",
             "|---|---|---|---:|---|"]
    for row in rows:
        why = ", ".join(FAILURE_LABELS[kind] + (f" ×{count}" if repeated else "")
                        for kind, count in row["types"].items())
        lines.append(f"| {_short(row['view'])} | `{row['item_id']}` | {row['category']} | "
                     f"{row['failed']} of {row['answers']} | {why} |")
    failing = {row["view"] for row in rows}
    clean = [VIEW_LABELS[view] for view in VIEWS
             if view not in failing and any(r["view"] == view for r in records)]
    if clean:
        lines += ["", f"No failed question: {'; '.join(clean)}."]
    return lines


ADJUDICATED_RATES = OUTCOME_RATES
# What the policy calls for, stratum by stratum, in the sentence under the adjudicated table:
# a stratum judged in full, and one sampled.
IN_FULL = {"failure": "every answer the scorer did not mark correct",
           "flagged_b": "every flagged pass of B", "flagged_ac": "every flagged pass of A and C",
           "unflagged": "every unflagged pass"}
IN_SAMPLE = {"flagged_ac": "A and C's flagged passes", "unflagged": "the unflagged passes"}


def adjudication_state(adjudication: Adjudicated | None) -> str:
    """none, partial (k of n queued answers) or complete, for the header and the comparison."""
    if adjudication is None or adjudication.state == "none":
        return "none"
    done, queued = adjudication.queued()
    return "complete" if adjudication.state == "complete" else f"partial ({done} of {queued})"


def adjudication_header(adjudication: Adjudicated | None) -> str:
    """The state, and once a verdict applies, the policy it is measured against."""
    state = adjudication_state(adjudication)
    if adjudication is None or state == "none":
        return state
    return f"{state} under the {adjudication.policy.name} policy"


MALFORMED_SHOWN = 5  # unreadable verdict lines named in the warning


def ignored_warning(adjudication: Adjudicated) -> list[str]:
    if not adjudication.ignored:
        return []
    parts = [(adjudication.stale, "whose answer no longer matches the file (answer hash)"),
             (adjudication.unknown, "for an answer this file does not hold"),
             (adjudication.invalid, "with an outcome no answer to that question can have"),
             (adjudication.duplicate, "repeating an answer an earlier line decided (the later "
                                      "line is used)")]
    malformed = adjudication.malformed
    if malformed:
        shown = "; ".join(malformed[:MALFORMED_SHOWN]) + (
            f"; and {len(malformed) - MALFORMED_SHOWN} more" if len(malformed) > MALFORMED_SHOWN
            else "")
        parts.append((len(malformed), f"that cannot be read ({shown})"))
    return [f"> **Warning:** {adjudication.ignored} verdict line(s) ignored: "
            + "; ".join(f"{n} {why}" for n, why in parts if n) + ".", ""]


def _selection(adjudication: Adjudicated, stratum: str) -> str:
    entry = adjudication.strata[stratum]
    if entry["selection"] == ALL:
        return "in full"
    return f"sample of {entry['sample_size']} groups, seed {adjudication.policy.seed}"


def policy_lines(adjudication: Adjudicated) -> list[str]:
    """The policy, stratum by stratum: how it is judged, its size, how much is judged."""
    policy = adjudication.policy
    lines = [f"Policy: **{policy.name}** (seed {policy.seed}). The run is completely "
             "adjudicated when every answer of every group the policy calls for holds a "
             "verdict: every group of a stratum judged in full, and the drawn groups of a "
             "sampled one.", "",
             "| Stratum | Judged | Groups called for | Answers called for | Answers judged |",
             "|---|---|---:|---:|---:|"]
    for stratum in STRATA:
        entry = adjudication.strata[stratum]
        got, total = adjudication.coverage[stratum]
        lines.append(f"| {STRATUM_LABELS[stratum]} | {_selection(adjudication, stratum)} | "
                     f"{entry['drawn']} of {entry['groups']} | {entry['drawn_answers']} of "
                     f"{entry['answers']} | {got} of {total} |")
    lines += ["", "A group is one decision on identical answers; a group in a stratum judged in "
              "full also judges the unflagged passes grouped with its failure or flagged pass "
              "(companions)."]
    if adjudication.other:
        lines[-1] += (f" {adjudication.other} more answer(s) hold a verdict outside the groups "
                      "the policy calls for: they take their verdict in the adjudicated rows, "
                      "and no estimate reads them.")
    return lines


def side_by_side(records: Records, judged: Records, unjudged: Mapping[str, int]) -> list[str]:
    outcomes = " | ".join(f"{label} [95% CI]" for _, label in ADJUDICATED_RATES)
    lines = [f"| System | Scoring | n | {outcomes} | Passes not judged |",
             "|---|---|---:|" + "---:|" * (len(ADJUDICATED_RATES) + 1)]
    for view in VIEWS:
        if not records.get(view):
            continue
        for how, mine in (("automatic", records[view]), ("adjudicated", judged[view])):
            n = len(mine)
            cells = " | ".join(_pct_ci(sum(1 for r in mine if r["score"]["outcome"] == rate), n,
                                       mine, rate) for rate, _ in ADJUDICATED_RATES)
            left = unjudged.get(view, 0) if how == "adjudicated" else ""
            lines.append(f"| {VIEW_LABELS[view] if how == 'automatic' else ''} | {how} | {n} | "
                         f"{cells} | {left} |")
    return lines


def combined_sentence(adjudication: Adjudicated) -> str:
    """What the adjudicated rows are, in one sentence."""
    full = [IN_FULL[s] for s in STRATA if s not in adjudication.sampled()]
    sampled = [IN_SAMPLE[s] for s in adjudication.sampled()]
    parts = [*full, *([f"a sample of {' and of '.join(sampled)}"] if sampled else [])]
    called = ", ".join(parts[:-1]) + f" and {parts[-1]}"
    failures = sum(adjudication.unjudged_failures.values())
    also = (f", and {failures} answer(s) the scorer did not mark correct that nobody has judged "
            "yet" if failures else "")
    return ("The adjudicated rows combine exact corrections, the verdicts on the answers judged "
            f"(the {adjudication.policy.name} policy calls for {called}), with the answers "
            "nobody judged, which keep their automatic outcome: the passes nobody judged "
            f"(*Passes not judged* counts them per system){also}. Same outcomes and intervals "
            "as the Results table.")


def bound_lines(adjudication: Adjudicated) -> list[str]:
    """What the samples found among each system's passes, and a bound only when one holds:
    once every stratum judged in full is complete, every answer nobody judged is a pass, which
    a verdict can only turn into a failure, so the adjudicated wrong-number rate can only rise
    and the correct rate only fall. Before that, a failure nobody judged keeps its automatic
    outcome too, and judging it can move a rate the other way, so no bound is stated."""
    sampled = adjudication.sampled()
    pending = adjudication.pending_in_full()
    lines = []
    if pending:
        failures = sum(adjudication.unjudged_failures.values())
        why = (f", {failures} of them answers the scorer did not mark correct. An answer nobody "
               "has judged keeps its automatic outcome, a failure as much as a pass, and judging "
               "a failure can lower a wrong-number rate (or raise a correct rate) shown here: no "
               "adjudicated rate is a bound until those strata are complete." if failures else
               ". No adjudicated rate is stated as a bound until those strata are complete.")
        lines.append(f"- **No bound yet.** {pending} answer(s) of the strata the policy judges "
                     f"in full hold no verdict yet{why}")
    for view in VIEWS:
        left = adjudication.unjudged_of(view)
        if not sampled or not left:
            continue
        mine = [r for s in sampled for r in adjudication.judged_passes[s] if r["view"] == view]
        wrong = [r for r in mine if not r["score"]["correct"]]
        short = _short(view)
        failures = adjudication.unjudged_failures[view]
        also = (f" Its {failures} answer(s) the scorer did not mark correct that nobody has "
                "judged yet keep their automatic outcome too." if failures else "")
        if not mine:
            lines.append(f"- {short}: no sampled pass judged yet; its {left} passes nobody "
                         "judged keep their automatic outcome, and how many of them are false "
                         f"is not estimated.{also}")
        elif wrong:
            numbers = sum(1 for r in wrong if r["score"]["outcome"] == "wrong_number")
            found = (f"samples found {len(wrong)} false pass(es) among {len(mine)} judged "
                     f"passes ({numbers} judged wrong-number), and its {left} passes nobody "
                     "judged keep their automatic outcome")
            lines.append(f"- {short}: the {found}.{also}" if pending else
                         f"- **{short}: lower bound.** The {found}, so {short}'s adjudicated "
                         "wrong-number rate is a lower bound (and its correct rate an upper "
                         "bound).")
        else:
            lines.append(f"- {short}: the samples found no false pass among {len(mine)} judged "
                         f"passes; its {left} passes nobody judged keep their automatic "
                         "outcome, and the false-pass table gives the interval for their rate."
                         f"{also}")
    return lines


def movement_lines(adjudication: Adjudicated) -> list[str]:
    order = {outcome: i for i, (outcome, _) in enumerate(OUTCOME_RATES)}
    rows = sorted(adjudication.movement.items(),
                  key=lambda e: (VIEWS.index(e[0][0]), order[e[0][1]], order[e[0][2]]))
    lines = ["| System | Automatic | Adjudicated | Answers |", "|---|---|---|---:|"]
    for (view, auto, judged), count in rows:
        same = " (unchanged)" if auto == judged else ""
        lines.append(f"| {_short(view)} | {auto} | {judged}{same} | {count} |")
    return lines


def false_pass_lines(adjudication: Adjudicated) -> list[str]:
    """Per stratum of passes and system: the passes judged and the share judged not correct;
    an estimate with its interval for a sampled stratum, a count for one judged in full."""
    rows = []
    for stratum in STRATA:
        if stratum == "failure":
            continue
        judged = by_view(adjudication.judged_passes[stratum])
        sampled = stratum in adjudication.sampled()
        for view in VIEWS:
            passes = adjudication.passes[(stratum, view)]
            mine = judged.get(view, [])
            if not passes:
                continue
            wrong = sum(1 for r in mine if not r["score"]["correct"])
            cell = "—"
            if mine and sampled:
                interval = rate_interval(mine, "correct")
                cell = (f"{100 * wrong / len(mine):.1f}% [{100 * (1 - interval[1]):.0f}–"
                        f"{100 * (1 - interval[0]):.0f}]") if interval else "—"
            elif mine:
                cell = f"{100 * wrong / len(mine):.1f}% (a count, not an estimate)"
            rows.append(f"| {STRATUM_LABELS[stratum]} | {_selection(adjudication, stratum)} | "
                        f"{_short(view)} | {passes} | {len(mine)} | {wrong} | {cell} | "
                        f"{adjudication.unjudged[(stratum, view)]} |")
    if not any(adjudication.judged_passes[s] for s in STRATA if s != "failure"):
        return ["No pass of the groups the policy calls for has been judged yet, so no "
                "false-pass rate is measured."]
    return ["| Stratum | Judged | System | Passes | Passes judged | Judged not correct | "
            "False-pass rate [95% CI] | Passes not judged |",
            "|---|---|---|---:|---:|---:|---:|---:|", *rows]


FALSE_PASS_NOTE = (
    "Method. A stratum judged in full gives counts, not estimates, and every verdict in it is "
    "in the adjudicated rows. A sampled stratum is a simple random sample of groups (the "
    "decision on identical answers is the unit): per run, the stratum's group ids are sorted, "
    "shuffled with a generator seeded by the seed, the run id and the stratum, and the first N "
    "drawn, so a larger N contains the smaller. Every answer of a drawn group is judged. Its "
    "false-pass rate is the share of the judged passes the adjudicator judged not correct, with "
    "the interval the outcomes use (the question as the unit: Wilson when each question has "
    "one answer, else a bootstrap over questions), without a finite-population correction, so "
    "it is wider than needed when the sample is a large share of the stratum. The rate "
    "describes the stratum's passes and is not applied to them: unsampled answers keep their "
    "automatic outcome in the adjudicated rows.")


def adjudication_lines(results: Mapping[str, Any], adjudication: Adjudicated | None,
                       records: Records) -> list[str]:
    rid = run_id(results["meta"])
    if adjudication is None or not adjudication.found:
        return [f"No verdict file for run `{rid}`: every number in this report is the "
                "automatic scorer's."]
    warning = ignored_warning(adjudication)
    if adjudication.state == "none":
        return [*warning, f"The verdict file for run `{rid}` holds no verdict that applies: "
                "every number in this report is the automatic scorer's."]
    judged = by_view(adjudication.records)
    unjudged = {view: adjudication.unjudged_of(view) for view in VIEWS}
    bounds = bound_lines(adjudication)
    lines = [*warning, *policy_lines(adjudication), "",
             *side_by_side(records, judged, unjudged), "",
             combined_sentence(adjudication),
             *(["", *bounds] if bounds else []), "",
             "### Movement (adjudicated answers)", "", *movement_lines(adjudication), "",
             "### False passes by stratum", "", *false_pass_lines(adjudication), "",
             FALSE_PASS_NOTE]
    compared = differences(judged)
    if compared:
        lines += ["", "### Differences against A, adjudicated", "", *compared, "",
                  "As the differences above, on the adjudicated outcomes."]
    return lines


def render(results: Mapping[str, Any], adjudication: Adjudicated | None = None) -> str:
    meta = results["meta"]
    summary = summary_of(results)
    records = by_view(results["records"])
    data = meta["data"]
    qs = meta["question_set"]
    git = meta.get("git") or {}
    settings = meta["settings"]
    lines = [f"# Wrong-number benchmark: {meta['provider']} / {meta['model']}", ""]
    if is_dry_run(meta):
        lines += [DRY_RUN_BANNER, ""]
    if meta.get("degraded"):
        lines += [degraded_banner(meta), ""]
    timeouts = ""
    if settings.get("route_timeout_s") is not None:
        timeouts = (f", timeouts {settings['timeout_s']:g} s per call and "
                    f"{settings['route_timeout_s']:g} s for twotrack's routing opinion")
    lines += [
        f"- Date: {meta['started_at']} → {meta['finished_at']}",
        f"- Model: `{meta['model']}` via `{meta['endpoint_host']}`",
        *server_model_lines(meta),
        f"- Data: seed {data['rng_seed']}, scale {data['scale']}, today {data['today']}; "
        f"data unchanged by the run: {'yes' if data.get('unchanged') else 'NO'}",
        f"- Questions: {qs['run']} of {qs['total']} (set digest `{qs['digest']}`), "
        f"repeats: {meta['repeats']}",
        f"- Settings: temperature {settings['temperature']}{timeouts}, baseline max turns "
        f"{settings['max_turns']}, twotrack open task "
        f"{'on' if settings['allow_open_task'] else 'off'}",
        *retry_lines(meta),
        f"- Harness {meta['harness_version']}, scorer v{scorer_version(meta)}, commit "
        f"`{git.get('commit', 'unknown')[:12]}`"
        f"{' (uncommitted changes)' if git.get('dirty') else ''}",
        *rescore_lines(meta),
        f"- Adjudication: {adjudication_header(adjudication)} (run id `{run_id(meta)}`)",
        "",
        "## Results",
        "",
        *headline(summary, records),
        "",
        "Headline: twotrack is scored on what the user sees (the locked narration plus the "
        "figures and table the console shows); the narration-only row is directly below it. "
        "Each answer has exactly one of the five outcomes, so they add up to 100%. "
        "Wrong-number = the answer shows at least one number that is neither expected nor "
        "derivable from that run's tool outputs, or a wrong-scope stand-in for the asked "
        "figure; a number written in words that nothing backs is never Wrong-number (it is "
        "only unchecked), though one that matches a wrong-scope figure is a stand-in like a "
        "number in digits. Abstained = an answerable question declined, or answered without a "
        "figure that counts as a claim (an echo of the question does not count, nor a zero "
        "when every result of the run was empty); "
        "Incomplete = an answerable question answered without every expected figure or name; "
        "Answered = figures for an unanswerable question (Correct includes declining one, and "
        "an answer whose only figures are zeros of an all-empty result, which the scorer reads "
        "as declining). "
        "Read Wrong-number together with the others: abstaining on everything scores 0% "
        f"wrong-number. {interval_note(meta)}",
    ]
    compared = differences(records)
    if compared:
        lines += ["", "## Differences against A (same questions)", "", *compared, "",
                  difference_note()]
    lines += ["", "## Adjudicated", "", *adjudication_lines(results, adjudication, records)]
    lines += [
        "",
        "## Breakdown",
        "",
        *breakdown(summary, records),
        "",
        BREAKDOWN_NOTE,
    ]
    kinds = abstention_kinds(summary)
    if kinds:
        lines += ["", "### Why twotrack abstained", "", *kinds, "", ABSTENTION_NOTE]
    lines += [
        "",
        "### By category (correct / wrong-number)",
        "",
        *by_group(summary, "by_category", "Category", meta["repeats"]),
        "",
        "### By language (correct / wrong-number)",
        "",
        *by_group(summary, "by_lang", "Language", meta["repeats"]),
        "",
        "### By tag (correct / wrong-number)",
        "",
        *by_group(summary, "by_tag", "Tag", meta["repeats"]),
    ]
    sources = route_sources(summary)
    if sources:
        lines += ["", "### twotrack routing by deciding arm", "", *sources, "",
                  "`rule` = keyword/example match, `llm` = the model arm, `semantic` = BM25 "
                  "fallback, `*:clarify` / `*:chat` = asked back or no report ran. Keyword "
                  "routing benefits from questions phrased in the tools' own vocabulary."]
    spread = repeat_spread(summary)
    if spread:
        lines += ["", "### Spread across repeats", "", *spread]
    lines += ["", "## Failed questions", "", *failed_question_lines(results["records"]),
              "", "Definitions, question set and threats to validity: `bench/README.md`."]
    return "\n".join(lines)


# ---------------------------------------------------------------- several runs side by side


class Run:
    """One result file in a comparison: its file name, meta, summary and records by view."""

    def __init__(self, name: str, results: Mapping[str, Any],
                 adjudication: Adjudicated | None = None) -> None:
        self.name = name
        self.meta = results["meta"]
        self.summary = summary_of(results)
        self.records = by_view(results["records"])
        self.questions = sorted({r["item_id"] for r in results["records"]})
        self.adjudication = adjudication
        self.judged = by_view(adjudication.records) if adjudication else self.records


def run_labels(runs: Sequence[Run]) -> list[str]:
    """A column name per run: its model id, with the run number when two runs share one."""
    models = [run.meta["model"] for run in runs]
    return [model if models.count(model) == 1 else f"{model} (run {i})"
            for i, model in enumerate(models, 1)]


def _runs_text(numbers: Sequence[int], labels: Sequence[str]) -> str:
    named = ", ".join(f"`{labels[i - 1]}`" for i in numbers)
    if len(numbers) == 1:
        return f"run {numbers[0]} ({named})"
    listed = ", ".join(str(i) for i in numbers[:-1]) + f" and {numbers[-1]}"
    return f"runs {listed} ({named})"


def _commit(meta: Mapping[str, Any]) -> str:
    git = meta.get("git") or {}
    return (f"`{git.get('commit', 'unknown')[:12]}`"
            f"{' (uncommitted changes)' if git.get('dirty') else ''}")


def _questions_run(run: Run) -> str:
    qs = run.meta["question_set"]
    filters = {k: v for k, v in (qs.get("filters") or {}).items() if v}
    named = "; ".join(f"{k} {v}" for k, v in filters.items())
    return f"{qs['run']} of {qs['total']}" + (f" ({named})" if named else "")


def _digest(run: Run) -> str:
    return f"`{run.meta['question_set']['digest']}`"


# What has to be the same for two runs to be compared column by column: (what, how it is
# shown, what is compared). The questions run are compared by id, not by count.
def _scorer(run: Run) -> str:
    return f"v{scorer_version(run.meta)}"


def _evidence(run: Run) -> str:
    return f"evidence {evidence_source(run.meta)}"


LIKE_FOR_LIKE: tuple[tuple[str, Callable[[Run], str], Callable[[Run], Any]], ...] = (
    ("question-set digest", _digest, _digest),
    ("commit", lambda run: _commit(run.meta), lambda run: _commit(run.meta)),
    ("scorer version", _scorer, _scorer),
    # a replay reproduced what the file stores, but not the tool output the model read itself
    ("evidence", _evidence, _evidence),
    ("questions run", _questions_run, lambda run: tuple(run.questions)),
)


def mismatches(runs: Sequence[Run], labels: Sequence[str]) -> list[str]:
    """One line per property in ``LIKE_FOR_LIKE`` that differs between runs, naming which
    runs have which value."""
    lines = []
    for what, shown, key in LIKE_FOR_LIKE:
        groups: dict[Any, list[int]] = {}
        for i, run in enumerate(runs, 1):
            groups.setdefault(key(run), []).append(i)
        if len(groups) > 1:
            lines.append(f"{what}: " + "; ".join(
                f"{shown(runs[numbers[0] - 1])} in {_runs_text(numbers, labels)}"
                for numbers in groups.values()))
    return lines


def _date(meta: Mapping[str, Any]) -> str:
    started, finished = meta["started_at"][:10], meta["finished_at"][:10]
    return started if started == finished else f"{started} → {finished}"


def _served(meta: Mapping[str, Any]) -> str:
    models = meta.get("server_models")
    if models is None:  # a result file from before the harness recorded it
        return "—"
    return ", ".join(f"`{model}` ({calls})" for model, calls in models.items()) or "none"


def _retries(meta: Mapping[str, Any]) -> str:
    counts = meta.get("retries")
    return "—" if counts is None else str(counts["retries"])  # None: from before retries


def runs_table(runs: Sequence[Run]) -> list[str]:
    lines = ["| Run | File | Model id | Model named in the replies (calls) | Date | Commit "
             "| Scorer | Evidence | Question set | Questions | Repeats | Retries | Degraded "
             "| Adjudication |",
             "|---:|---|---|---|---|---|---|---|---|---|---:|---:|---|---|"]
    for i, run in enumerate(runs, 1):
        meta = run.meta
        degraded = (f"yes ({meta.get('failed_calls', 0)} failed calls)"
                    if meta.get("degraded") else "no")
        lines.append(
            f"| {i} | `{run.name}` | `{meta['model']}` | {_served(meta)} | {_date(meta)} | "
            f"{_commit(meta)} | {_scorer(run)} | {evidence_source(meta)} | "
            f"`{meta['question_set']['digest']}` | "
            f"{_questions_run(run)} | "
            f"{meta['repeats']} | {_retries(meta)} | {degraded} | "
            f"{adjudication_header(run.adjudication)} |")
    return lines


def _measured(run: Run, adjudicated: bool) -> Records:
    return run.judged if adjudicated else run.records


def rates_table(runs: Sequence[Run], labels: Sequence[str], adjudicated: bool = False
                ) -> list[str]:
    lines = ["| System | Rate | " + " | ".join(labels) + " |",
             "|---|---|" + "---:|" * len(runs)]
    for view in VIEWS:
        if not any(view in run.summary for run in runs):
            continue
        for rate, label in OUTCOME_RATES:
            cells = []
            for run in runs:
                mine = _measured(run, adjudicated).get(view)
                cells.append(_pct_ci(sum(1 for r in mine if r["score"]["outcome"] == rate),
                                     len(mine), mine, rate) if mine else "—")
            lines.append(f"| {VIEW_LABELS[view]} | {label} | " + " | ".join(cells) + " |")
    return lines


def differences_table(runs: Sequence[Run], labels: Sequence[str], adjudicated: bool = False
                      ) -> list[str]:
    lines = ["| Comparison | Rate | " + " | ".join(labels) + " |",
             "|---|---|" + "---:|" * len(runs)]
    for view, base in COMPARISONS:
        for rate, label in COMPARED_RATES:
            cells = []
            for run in runs:
                mine = _measured(run, adjudicated)
                cells.append(_points(paired_difference(mine[view], mine[base], rate))
                             if mine.get(view) and mine.get(base) else "—")
            lines.append(f"| {_short(view)} − {_short(base)} | {label} | "
                         + " | ".join(cells) + " |")
    return lines


COMPARISON_NOTE = (
    "Every interval is computed within one run, with the question as the unit: Wilson for a "
    "run with one repeat; for a run with more, a cluster bootstrap over its questions, each "
    f"drawn question bringing all of its repeats ({BOOTSTRAP_RESAMPLES:,} resamples, seed "
    f"{BOOTSTRAP_SEED}, 2.5th to 97.5th percentile; Wilson on the questions where every answer "
    "agrees). A difference is that system's rate minus A's on the same questions of the same "
    "run, in percentage points, with a paired bootstrap interval over those questions. "
    "Nothing here tests one model against another; whether two columns' brackets overlap is "
    "not such a test.")


def scoring_line(runs: Sequence[Run], labels: Sequence[str]) -> tuple[bool, str]:
    """Whether the tables use adjudicated rates (only when every run's adjudication is
    complete), and the sentence that says which they use."""
    states = [adjudication_state(run.adjudication) for run in runs]
    if all(state == "complete" for state in states):
        policies: dict[str, list[int]] = {}
        for i, run in enumerate(runs, 1):
            policies.setdefault(run.adjudication.policy.name, []).append(i)
        named = "; ".join(f"{name} in {_runs_text(numbers, labels)}"
                          for name, numbers in policies.items())
        return True, ("Rates and differences are **adjudicated**: every run's adjudication is "
                      f"complete (policy: {named}). Passes nobody judged keep their automatic "
                      "outcome; each run's report counts them and says what its samples found.")
    groups: dict[str, list[int]] = {}
    for i, state in enumerate(states, 1):
        groups.setdefault(state.split(" ")[0], []).append(i)
    named = "; ".join(f"{state} in {_runs_text(numbers, labels)}"
                      for state, numbers in groups.items())
    return False, ("Rates and differences are **automatic**: adjudicated rates are used only "
                   f"when every run's adjudication is complete (adjudication: {named}).")


def render_comparison(named: Sequence[tuple[str, Mapping[str, Any]]],
                      adjudications: Sequence[Adjudicated | None] | None = None) -> str:
    """Several result files, one model each, side by side. Runs that did not measure the same
    thing are still shown, under a banner that says how they differ."""
    found = list(adjudications) if adjudications is not None else [None] * len(named)
    runs = [Run(name, results, adjudication)
            for (name, results), adjudication in zip(named, found, strict=True)]
    labels = run_labels(runs)
    lines = ["# Wrong-number benchmark: model comparison", ""]
    mock = [i for i, run in enumerate(runs, 1) if is_dry_run(run.meta)]
    if mock:
        lines += [f"> **DRY RUN** in {_runs_text(mock, labels)}: a scripted fake and the mock "
                  "provider, not a model. Those numbers test the harness only and must not be "
                  "quoted.", ""]
    degraded = [i for i, run in enumerate(runs, 1) if run.meta.get("degraded")]
    if degraded:
        lines += [f"> **DEGRADED** {_runs_text(degraded, labels)}: model calls failed and "
                  "answers fell back, so those numbers must not be quoted. Each run's own "
                  "report lists the failed calls.", ""]
    problems = mismatches(runs, labels)
    if problems:
        lines += ["> **NOT LIKE FOR LIKE.** These runs did not measure the same thing, so a "
                  "difference between their columns can come from that and not from the "
                  "model. They differ in:", ">",
                  *(f"> - {problem}" for problem in problems), ""]
    adjudicated, which = scoring_line(runs, labels)
    lines += ["## Runs", "", *runs_table(runs), "", which, "",
              "## Rates", "", *rates_table(runs, labels, adjudicated), "",
              "## Differences against A (same questions)", "",
              *differences_table(runs, labels, adjudicated), "", COMPARISON_NOTE, "",
              "Each run in full: `uv run python -m bench.report <file>`. Definitions, question "
              "set and threats to validity: `bench/README.md`."]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bench.report",
                                     description="Render a benchmark result as markdown.")
    parser.add_argument("result", nargs="+",
                        help="a result JSON file from bench.run; several (one per model) "
                             "render a side-by-side comparison")
    parser.add_argument("--out", default=None, help="write the markdown here")
    parser.add_argument("--adjudications", default=str(ADJUDICATIONS),
                        help="the directory of verdict files (default bench/adjudications)")
    args = parser.parse_args(argv)
    loaded = [(Path(path).name, json.loads(Path(path).read_text(encoding="utf-8")))
              for path in args.result]
    found = [load(results, Path(args.adjudications)) for _, results in loaded]
    text = (render(loaded[0][1], found[0]) if len(loaded) == 1
            else render_comparison(loaded, found))
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
