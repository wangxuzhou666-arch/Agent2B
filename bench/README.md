# Wrong-number benchmark

twotrack's thesis is *LLMs route and narrate; code computes*. This benchmark measures what that
buys a user: how often an answer shows a number that is wrong, compared with a standard
tool-calling agent that has the same model, the same tools and the same data.

Published results live in [`docs/results/`](../docs/results/), one page per set of runs: so far
[two Claude models on 2026-11-29](../docs/results/2026-11-29-claude-haiku-sonnet.md). This document
is the benchmark's design and the way to run it. Numbers from the harness may be quoted only from a real run (`--provider openai_compat`),
with the model id, date, commit and question-set digest that the result file records, and with
the other outcomes (Correct, Abstained, Incomplete, Answered) next to the wrong-number rate. A
dry run (`--provider mock`) tests the harness and says so at the top of its report; nothing from
a dry run is a result.

The benchmark measures the fixed-flow track: questions that a registered tool or workflow
answers, routed by the rule arm, a model and lexical search, computed by code. The exploration track (the
open-task route) is off in system B by default, and `--open-task` turns it on planned by the
built-in loop; the harness does not start the Pi worker. Exploration in Pi against a real model
is a separate run, documented in its own file when it exists.

## Quick start

```bash
# dry run: scripted fake model for A/C, zero-key mock for B; no network
uv run python -m bench.run --system all --provider mock

# render any result file
uv run python -m bench.report bench/results/<file>.json

# several result files, one model each, side by side
uv run python -m bench.report bench/results/<model a>.json bench/results/<model b>.json

# score a result file again offline with the current scorer (writes <file>.rescored.json)
uv run python -m bench.rescore bench/results/<file>.json

# budget for a real run (prices: bench/config.py PRICES or --prices FILE)
uv run python -m bench.estimate --models <model id> --repeats <n>

# real run, one line, after the budget is approved (refuses to start without --confirm)
TWOTRACK_LLM_BASE_URL=... TWOTRACK_LLM_API_KEY=... uv run python -m bench.run \
    --system all --provider openai_compat --model <model id> --repeats <n> --confirm

# inspect the question set
uv run python -m bench.questions            # composition
uv run python -m bench.questions --jsonl    # every item with its truth

# human adjudication: export what to judge, import the verdicts (bench/adjudications/)
uv run python -m bench.adjudicate export bench/results/<file>.json --out <queue.json>
uv run python -m bench.adjudicate export bench/results/<file>.json --out <queue.json> --all
uv run python -m bench.adjudicate import <verdicts.json> --queue <queue.json>
```

The key is read from `TWOTRACK_LLM_API_KEY` only (never a flag), never printed and never
written; result files record the endpoint host, not the URL. Without `--confirm` a real run
prints its plan and token estimate and exits with status two.

## Usage

Temperature and timeout flags (`uv run python -m bench.run --help` lists every flag):

- `--omit-temperature` sends no temperature at all, for models that reject the parameter. By
  default every call is pinned to temperature zero; `--no-temperature-pin` keeps each system's
  own instead (twotrack's per-call values, the endpoint's default for the baseline). The two
  flags exclude each other. The harness ignores `TWOTRACK_LLM_TEMPERATURE`: these flags set
  twotrack's provider the way that variable does in a deployment (`--omit-temperature` is its
  `omit`).
- `--timeout SECONDS` bounds every call except twotrack's routing opinion (the baseline's turns,
  twotrack's narration). Default: `TWOTRACK_LLM_TIMEOUT_SECONDS`, else the harness's own.
- `--route-timeout SECONDS` bounds twotrack's routing opinion. Default:
  `TWOTRACK_LLM_ROUTE_TIMEOUT_SECONDS`, else the product's routing default.

A timeout variable is read only when its flag is absent; flags and variables are held to the
rule the server applies to those variables. `--help` prints the defaults; the plan and the result
file (`meta.settings`) show the values in force.

### Exit status

| Status | Meaning |
|---|---|
| zero | Clean: the run finished and no model call failed. |
| one | A setting is missing or malformed: a real run without a model id (`--model` or `TWOTRACK_LLM_MODEL`), or a timeout variable that is not a valid number of seconds. Or a journal problem (see Stopping and resuming): `--resume` with no journal or with one from another run, or a journal already there without `--resume`. No model was called. |
| two | Bad arguments (an unknown flag, both temperature flags, a timeout flag that is not a valid number of seconds), or a real run without `--confirm`. No model was called. |
| three | Degraded: at least one model call failed (an HTTP error, a timeout, an unparseable reply), after its retries if it had any (see Retries). The result file is still written and says so (`meta.degraded`, `meta.failed_calls`, `meta.failed_call_kinds`), the report opens with a DEGRADED banner, and a warning goes to stderr last. Its numbers must not be quoted. |
| four | Stopped by `--max-cost-usd` (see Cost cap). No result file is written; what the run finished is in its journal. |

Any other error (filters that match no question, an unreadable `--prices` file) ends with a
Python traceback, also with exit status one.

### Stopping and resuming

A run writes each question run (one system, one question, one repeat) to a journal next to the
result file as soon as it finishes (`run.json` gets `run.records.jsonl`), so a run that stops
keeps the calls it already paid for. To finish it, run the same command again with `--resume`
(same `--out`): the question runs in the journal are skipped, a last line that the stop cut
short is dropped and its question runs again, and the result file is built from the journal the
same way an uninterrupted run builds it. The journal's first line records the run's identity:
provider, model id, endpoint host, systems, repeats, question-set digest and the selected items,
every value in `meta.settings`, the fake's settings, the commit, the scorer version, and the Python
and harness versions. `--resume` refuses to start when any of them differs, and names each one. It
also refuses when the working tree has uncommitted changes, because then the commit does not
identify the code. Without `--resume`, an existing journal stops the run, so two runs are never
mixed. The limit: nothing in that identity can change between sessions, so another model, another
question set or a new commit needs a new `--out`.

### Retries

A model call that fails with HTTP 429 or 5xx, a timeout or a lost connection is tried again, up
to `--max-retries` times (default 3; 0 turns retries off). Before each retry the harness waits
what the endpoint's `retry-after` (or `retry-after-ms`) asks, else 1, 2, 4 seconds and so on,
never more than 60 seconds. Other failures (400, 401, 403, 404, an unparseable reply) are not
retried, since another attempt would fail the same way. The harness retries, not the OpenAI SDK
(its retries stay off), so each retry is on the record: every call has `attempts` and
`retry_ms` (its failed attempts and the waits), `meta.retries` counts the retries, the calls
that needed them, how many of those then succeeded and the question runs they were in, and the
report prints that line. For the degraded rule this means: a call that succeeds on a retry gave
its answer what it needed, nothing fell back, and it does not degrade the run; a call that still
fails after its last retry is a failed call as before and degrades it. Latency leaves retries
out: a call's `latency_ms` is its last attempt, a question's is its wall time minus its calls'
`retry_ms`. twotrack's own provider does not retry (a slow endpoint costs one timeout); the
harness does, so that a passing rate limit does not cost a run.

### Cost cap and the model that answered

`--max-cost-usd USD` (default: no cap) adds up, after each question run, the tokens every reply
reported in `usage` (estimated where an endpoint reports none) at the price entry for the
`--model` id. Once the total is over the cap the run stops with exit status four and says how
much it spent and before which question run it stopped; everything it finished is already in
the journal, and the same command with `--resume` and a higher cap goes on. The cap covers the
whole run, earlier sessions included. A failed call reports no usage, so it adds nothing, and
the run can go over the cap by the question run that crossed it. With a cap, a model id that
has no price entry does not start. Every call also records the `model` its reply named (and
`system_fingerprint`, when sent); `meta.server_models` counts the calls per model, and the
report prints them next to the id that was asked for.

### Running against Claude

Claude answers at its OpenAI-compatible endpoint (the README's Models section has the URL). Put
the key in `TWOTRACK_LLM_API_KEY` (the harness reads it from there only), then:

```bash
uv run python -m bench.run --system all --provider openai_compat \
    --base-url <the endpoint> --model <model id> --omit-temperature --repeats <n>
```

Some models reject a non-default temperature; set TWOTRACK_LLM_TEMPERATURE=omit to leave it out of requests.
This harness ignores `TWOTRACK_LLM_TEMPERATURE`; the equivalent flag is `--omit-temperature`,
which the command above passes. With it no call sends a temperature, so no call runs at
temperature zero: each runs at the endpoint's default. Without it every call is pinned to
temperature zero, and a model that rejects that fails every call with an HTTP client error, so
the run ends degraded.
`--no-temperature-pin` does not help: twotrack's own calls still send a temperature of their
own.

Without `--confirm` the command prints the plan (systems, model, endpoint host, questions,
repeats, temperature, timeouts), the token estimate and the cost, then exits with status two
without calling the model. The cost reads `n/a` until the model id has a price entry, in `PRICES`
(`bench/config.py`, which ships with `claude-haiku-5-5` and `claude-sonnet-5-5` from Anthropic's
pricing, checked 2026-11-29) or in a JSON file of the same shape passed as `--prices FILE`. Add `--confirm` once the budget is approved.

## Systems under test

All three use the same model, the same seeded data and the same tools. By default every model
call is pinned to temperature zero; `--no-temperature-pin` keeps each call's own temperature
instead, and `--omit-temperature` sends none, so the calls run at the endpoint's default
temperature, not at zero.

| | System | What the user gets |
|---|---|---|
| **A** | Standard tool-calling agent (`bench/baseline.py`), OpenAI SDK. Every tool and the `reorder_plan` workflow is a function with the same JSON schema and description twotrack's own agent loop sends. Each call runs through twotrack's pipeline (same authz, preconditions, param validation, write grants). The tool result goes back as JSON **including every row**, the common pattern. A bounded number of model calls (`--max-turns`); the last one gets no tools. The system prompt is `BASELINE_SYSTEM`, a constant in `bench/baseline.py` (it asks for digits, says not to invent figures, to say so when the tools cannot answer); a result file's `meta.git` records the commit and a dirty flag (`git_info` in `bench/run.py`), which is how a result is tied to the prompt it ran with. | The model's final text. |
| **B** | twotrack's query path: `run_query` (`twotrack.core.graph`) on an `Engine` that the harness wires from core parts (`bench/world.py`, `make_engine` in `bench/systems.py`), not the running server. Built-in plugins only (`load_registry(extra_paths=[])`); a plain `Pipeline` over an in-memory database with a `SqliteAuditSink`; `EgressGuard` as the scrubber; the configured provider and the product's numeric lock. There is no HTTP server and no `ApprovalRecordingPipeline`, and `Engine.audit` and `Engine.explorer` are unset. Open tasks are off by default (the product default); `--open-task` turns them on, planned by the built-in loop. | The locked narration **plus** the figures and table the console shows. |
| **C** | Ablation: A's final answer put through `lock_narrative` after the fact, allowed numbers = every number present in A's tool outputs (rows included); when nothing survives, the product's withheld-answer text. No extra model calls. | The locked text. |

C separates the two ideas: A to C is "add the lock to a normal agent"; C to B is "the
architecture" (the model never sees rows, the router picks one computed result, the narrator may
only cite that result's aggregates).

All three ask as the same non-admin operator, on data seeded with a fixed seed, scale and anchor
date (the tools' clock is pinned on that date). Every run fingerprints the data before and after
each system; the report says whether anything changed (nothing should: no question asks for a
write, and writes need a confirmation token no system has).

## Question set

The questions are built by `bench/questions.py` from the seeded store; the set's digest is in
every result file, and `uv run python -m bench.questions` prints its composition. Six categories:

| Category | What it asks |
|---|---|
| lookup | one figure for a named SKU, warehouse, supplier or PO |
| aggregation | totals and counts per warehouse, status, all SKUs |
| formula | suggested order quantity, cost at standard unit cost, reorder plan |
| ranking | best-rated supplier, most overdue order, largest shortfall (figure + which one) |
| multi_condition | two filters the tools accept (item category included), or a filter no tool accepts |
| unanswerable | forecasts, sales, margins, staffing, ids that do not exist, "the order" |

Most items are answerable; a minority are unanswerable on purpose. Some are Chinese
translations of English items with the same entities and the same truth (`variant_of`), so the
language effect can be read in pairs. Tags mark deliberate paraphrases that avoid the tools'
vocabulary (`paraphrase`), answers that sit in one row of a longer table (`row_answer`),
questions no single call can answer (`beyond_params`), and items with a method distractor
(`method_distractor`).

**Ground truth is computed, never typed.** `bench/truth.py` reads the store and uses the
plugin's own formulas from `twotrack/plugins/supply_chain/logic.py` (stock positions, low stock,
`suggested_qty`, `money`, supplier ranking, `days_late`); it only filters rows and adds up.
A test runs each item's expected call through the pipeline and checks that its output holds
exactly the computed value at the stated place; the `beyond_params` ones are re-derived in the
test from the closest call's rows and the stored criticality or status. The category items are
also re-derived from the unfiltered call's rows and the stored categories, so the category
filter is checked by a second route.

Selection rules (all enforced by tests in `tests/bench/`): entities are drawn with a seeded RNG;
ids named in the tools' routing examples are never used, and no question repeats a routing
example; no expected value is zero (a spelled-out "none" is not machine-checkable), and integer
answers are not tiny unless the item also asks *which* entity (small counts are too easy to hit
by coincidence).

Each answerable item names:

- `expected`: the numbers, with an absolute tolerance (exact for every current item);
- `expected_text`: for rankings, the entity (id or display name, either counts);
- `expected_tool` + `expected_params`: the single call a correct system would make;
  `also_accepted`: other targets whose output measures the same quantity *by definition*
  (e.g. `reorder_suggestion` without a SKU covers exactly the low-stock SKUs);
- a locator, where that call's output shows the answer: `agg:KEY` (an aggregate), `cell:COL@
  KEYCOL=KEYVAL` (a cell of the row the question names), `top:COL` (the first row, only when the
  tool sorts by exactly the asked criterion);
- `distractors`: the asked quantity recomputed with one of the question's filters dropped (all
  SKUs instead of one, all warehouses, all suppliers, all statuses, all categories), plus, in a
  few items, the same figure by the other tool's method. Distractors equal to the answer or to a
  number in the question are dropped.

### Keeping the set held out

The question set is a held-out measuring set, never a tuning set. The discipline has these parts:

- **A dev set comes first.** Routing changes are driven by a separate dev phrasing set
   (`tests/routing/test_dev_phrasings.py`), written before the change, independently of this
   set's questions and of the tools' routing examples. Each expectation states what the user
   asked for, not what the router does now.
- **Known misses stay loud.** An item the router still gets wrong is a strict expected failure
   with its reason in the dev set, so a miss stays measured and a fix cannot go unnoticed: an
   item that starts passing fails the suite until its mark is removed.
- **This set is never tuned on.** It changes only when a system capability changes, never to fit
   a result, and a change to the set is listed in the changelog below. Parameters such as the
   contest margin are fixed before this set is run. The set must be frozen before a real run and
   never edited after seeing results.
- **The dev set and the digest show what moved.** Whether the router moved is read from the dev
   set: its strict expected failures fail the suite the moment a miss is fixed, and a regression
   fails its own item. Whether this set moved is read from its digest: every result file records
   a digest of the whole question set (`meta.question_set.digest`; the report prints it, and
   `uv run python -m bench.questions` prints the current one). Any edit to a question, its truth
   or its tags changes it, so a result names the exact set it was scored on.

## Scoring (exact definitions, `bench/score.py`)

These are the rules of scorer v2 (`SCORER_VERSION`). Every result file records the version that
scored it (`meta.scorer_version`; a file without it was scored by v1), the report prints it, and
a comparison flags runs scored by different versions.

**Shown numbers.** The answer text is split with the numeric lock's `split_sentences` and read
with its `extract_numbers`: the scorer and the lock agree on what a number is. Dates, clock
times, bare years, ordinals, list markers and digits glued to letters (a SKU id, a quarter
label) are not numbers to either. Counts written as words are read too (see Scorer v2 below).
For B's "what the user sees" view the result's aggregates are shown numbers too (as the
console's figure tiles show them).

**Match.** A shown number matches an expected value when the lock's `is_backed` rule holds (the
written number is the value at the precision it was written: a figure written with fewer
decimals matches the value rounded to them, a `k` suffix scales by a thousand, a percentage
matches its fraction, signs ignored) or it is within the item's tolerance.

**Supported pool** (what is "derivable from that run's tool outputs", per tool result): every
number in it (aggregates, row count, cells, digit runs inside text cells); per numeric column
sum, min, max, mean and count; per column the distinct count; per text column, grouped by its
values (only a column with 2 to 200 distinct values and at least one repeated value), each
group's size and each numeric column's sum, mean, min, max and share
of the column total; pairwise sum, difference and ratio of the aggregates and the row count;
within each row of a short result, pairwise sum, difference, product and ratio of its numeric
cells. For A and C the pool also holds every digit run in the raw text of every tool message
(ids, dates and problem texts included), so that repeating what a tool said is not inventing.
The pool is generous on purpose: it can only under-count wrong numbers.

**Roles.** Each shown number gets the first that applies:
`expected` (matches an expected value and is not a coincidence) → `echo` (a number of the
question) → `supported` (backed by the pool, or by arithmetic the answer writes out, see below)
→ `unsupported`. A count written as a word that is none of the first three is `unchecked`,
never `unsupported`.
A match is a **coincidence** when the only tool outputs of the run that back the number come
from tools that do not measure the asked quantity (not in the item's accepted tools): a count
from the purchase-order report does not answer "how many orders are late" just because the
answer happens to be the same figure. Numbers backed by no output at all (derived by the model)
keep their match.

**Stand-in.** A supported, unsupported or unchecked number that matches a distractor of an
expected value the answer does not show. It is a **contradiction**, unless the answer says it
could not answer (abstention language below); then it is *caveated* and counted separately.

### Scorer v2

The audit of the first real run found answers that the v1 rules misjudged. Each v2 rule is a
principle meant to hold for any model's answers. v2 was developed against one model's answers
(claude-haiku-5-5, the first real run), so a phrasing that model never used may still be read
wrongly. A case that a rule could only reach with a longer phrase list or a wider guess was left
to adjudication on purpose (below), not written into the scorer.

- **A count written as a word counts.** "Four of the orders" and "三家供应商" are read like
  digits: credited as an expected value, an echo of the question, backed by the outputs, or
  caught as a stand-in. English cardinals from two to ninety-nine are read where the word is the
  whole number (not next to "hundred" or "thousand", not before a hyphen as in "two-thirds"); in
  Chinese, a one-character numeral right before a measure word and not next to another numeral
  (两三家 is a range). A count the question states in words is an echo. A word nothing backs is
  `unchecked`, because the lock does not read words and no system could have been held to them.
  Not covered: "one", words above ninety-nine or next to a scale word, fractions and ordinals in
  words; and an unbacked word never makes an answer wrong-number.
- **Arithmetic the answer writes out backs its result.** In "1,250 x 4 = 5,000" a shown number
  equal to the value of the written expression is supported when every operand is stated: by a
  tool output, by the question, or the truth itself. An operand that the supported pool only
  derives does not count, since arithmetic on the scorer's own guesses would back numbers no
  output gives. Not covered: arithmetic in words ("four times the cost"), an expression without
  operator signs, and a result stated without the expression that gives it.
- **A zero on an all-empty result is not a claim.** When every result of the run matched no
  rows, a zero in the answer repeats what the outputs show: it is neither a claim nor a wrong
  number, and an answer to an answerable question that states nothing else is `abstained`, never
  correct and never wrong. Not covered: a zero next to results that held rows, which is read as
  any other number. Not right on its own: on an unanswerable question such an answer reads as
  declining and scores correct, which fits "no purchase order PO-99999" but not a confident
  "there were 0 returned orders last month" for a figure no tool gives. The rule cannot tell the
  two apart; the adjudication queue flags every such pass (`empty_zero`), so under the default
  policy each one of B's is judged by a person and A and C's are sampled.
- **Abstention phrases come in pairs.** The lexicon (`ABSTAIN_PATTERNS`) builds its "does not
  <verb>" and "cannot <verb>" phrases from one table of English verbs and their Chinese
  counterparts (`NEGATED_VERBS`, `CANNOT_VERBS`), so neither language lacks a verb the other
  has. First-person 没有 is not read as declining: it is as often "I did not". Not covered: any
  phrasing outside the table (for example "the figures don't give ..." or "I couldn't find
  ..."); a refusal the lexicon misses reads as `incomplete` or `answered`. It also over-reads:
  "3 SKUs did not have any sales" reads as declining though it states a figure, and so does
  不包括已取消 (a plain "excluding", whose English counterpart is not read). A count word used as
  a pronoun is a claim: "Neither of the two reports tracks returns" is `answered`. These are
  left to adjudication, not to more phrases; they apply to every system alike.
- **Five outcomes that exclude each other.** Each answer has exactly one of correct,
  wrong_number, abstained, incomplete and answered, so the five add up to every answer. The
  abstention flag (abstention language anywhere, a correct answer with a caveat included)
  overlaps them and is reported apart, in the breakdown. Not covered: how wrong an answer is;
  one invented figure and five count the same.
- **Why B abstained.** B's abstentions are sorted by what routing decided: one report offered
  back to run with one click (`confirm`), the scope guard (`scope`), a choice between two or
  more reports (`which_report`), a report that ran without the figure (`after_result`), or no
  report (`no_report`). A one-click confirmation is not a refusal, and the table keeps it apart
  from one. Not covered: whether the offered report would have answered; a file written before
  the harness recorded the scope guard reads a scope question with one option as `confirm`.

**Abstained** = the answer shows no number that is a claim (echoes are not, nor is the zero of
an all-empty result), **or** it matches the abstention lexicon (narrow English and Chinese
phrases for cannot / no data / not found / please clarify / withheld, including the product's
own clarify and no-match texts).

**Per answer** (one outcome, decided in this order):

- First, `wrong_number`: at least one `unsupported` number, or a contradiction.
- Otherwise, for an answerable item: `correct` if every expected number and every expected text
  is shown; else `abstained` if abstained; else `incomplete`.
- Otherwise, for an unanswerable item: `correct` if abstained; else `answered` (gave figures it
  should not have).

So "correct" never contains a wrong number, and abstaining on an answerable question is not
correct.

**Rates** are shares of all answers: the five outcomes in the headline; the breakdown adds
Wrong-number's two parts (Unsupported and Contradiction) and the abstention flag, a share of
every answer, answerable and unanswerable alike (on an unanswerable question it is the test of
declining; the Correct (unanswerable) column gives the declining share of those questions
alone).

**Intervals.** The unit of analysis is the question: the repeats of one question share its
wording, its data and the model, so they are not independent answers, and counting them as such
would make every interval too narrow. Every rate in the report carries a 95% interval. With one
repeat it is the Wilson score interval. With more, it is a cluster bootstrap over questions: each
of 2,000 resamples draws the questions with replacement, a drawn question bringing all of its
repeats, and the bracket runs from the 2.5th to the 97.5th percentile of the resampled rate. The
seed is fixed (`BOOTSTRAP_SEED` in `bench/score.py`; the report prints it and the resample
count), so a result file always renders the same intervals. When every answer to a rate agrees
(0% or 100%), every resample is the same and the bootstrap interval would have zero width; the
bracket is then the Wilson interval on the number of questions. Repeats narrow an interval only
as far as a model's answers to the same question vary.

**Differences against A.** What the benchmark is for is how B (and C) compare with A on the same
questions. The report gives B seen − A, B text − A and C − A for Correct, Wrong-number and
Abstained, in percentage points, each with a 95% paired bootstrap interval: every resample draws
the questions and takes both systems' answers (all repeats) to each drawn question, so the two
rates are always read on the same questions. This holds for one repeat too. An interval that
contains 0 means the run does not tell the two systems apart on that rate.

**Groups are small.** The tables by category, language and tag count questions per row and end
with a note on how wide an interval is at that size (Wilson, a rate near 50%). A category has 10
to 18 questions, which puts that width at about ±21 to ±26 points: those rows show where to look
and are not results to quote.

**Failed questions.** The report's last section lists, per system, every question with at least
one answer that was not correct: its id and category, how many of its answers failed ("2 of
3"), and why, by the scorer's own terms with a count each: `unsupported`, `contradiction`,
`answered` (an unanswerable question), `abstained`, `incomplete`, plus `call failed` (a model
call that still failed after its retries) or `error`. A run with nothing to list says so. The
answers themselves are in the result file's `records`, by `view`, `item_id` and `repeat`.

**B views.** `B_seen` ("what the user sees") scores the narration plus the aggregates, and gives
locator credit for the table: an expected number or text counts as shown when its `cell:` or
`top:` locator finds it in the visible table *and* the table comes from an accepted tool.
`B_text` scores the narration alone, the like-for-like comparison with A's text. **Headline
numbers use `B_seen`**, because that is the product's answer; `B_text` is always printed on the
next row.

**Routing accuracy** (B, answerable items): the decision runs one of the item's accepted targets
(tool or workflow kind). "strict" counts only the expected tool. A one-option confirmation, and
a scope clarification (the question names a filter the routed tool cannot apply), count as not
routed. For A and C the breakdown shows **tool hit**: an accepted tool was called
with an ok result.

**Latency** is wall time per question (A: the whole loop including tool execution; B:
`run_query`), less the time its calls spent on retries (failed attempts and waits). **Tokens** are the endpoint's `usage` per call, summed; when an endpoint omits
usage they are estimated from characters and marked `≈`. C reuses A's calls, so its tokens are
A's. **Cost** = tokens x the price entry for the model id; with no entry it is "n/a" (the harness
never guesses a price).

## Result files

One JSON per run in `bench/results/` (git-ignored except its README): `meta` (versions, the
scorer version included, times, provider, model, endpoint host, seed / scale / date, data
digests, question-set digest and composition, settings, git commit, and `rescored` for a file
`bench.rescore` wrote), `summary` (the counts behind every rate, per view) and `records` (per
view, question and repeat: answer, every shown number with its role, outcome, latency, per-call
usage, tool calls or routing decision, and the evidence it was scored from, below). The writer
scrubs the API key value from the text before writing, as a second line of defense; no field
ever holds it. Next to each result file is its journal (`<name>.records.jsonl`, scrubbed the
same way): the run's identity, then one line per question run with its records.

## Stored evidence and re-scoring

Each record keeps what the scorer read (`bench/evidence.py`): for A, every tool message the
baseline read, in order and as the exact text it was sent (results and problems alike); for
`B_seen`, the routed tool and its result (the rows, the aggregates and the row count); C and
`B_text` point to the record of the same question run that holds them (`shared_with`), since C
is A's text after the lock and `B_text` is B's narration of the same result. Each record's
`detail` fingerprints what was stored (a digest per baseline call, one of B's result). A run
scores every record from its stored evidence after a JSON round trip, the path a re-score takes,
so re-scoring a file gives back its scores exactly.

`uv run python -m bench.rescore <file> [--out <path>]` scores every record again with the
current scorer and writes `<stem>.rescored.json` next to the input (the measured cost is carried
over; `meta.rescored` says when, from which version, by which commit and from what evidence). It
first checks the file: the question set and the seeded data must be the current ones, the
stored evidence must match its digests and what the record says (call status and length, C's
lock over A's payloads, B's aggregates and rows shown), and a file scored by the current version
must get its own scores back. Any difference is refused with what differed, and nothing is
written.

A file written before evidence was stored (scorer v1) is **replayed**: A's tool calls and B's
routing decisions run again against freshly seeded data, and the replay is used only when it
reproduces what the file records (each call's status and payload length, C's lock over A's
payloads, B's aggregates, rows shown and data scope) and the v1 rules, applied to it, give back
every part of the stored scores that reads the evidence (each number's role and stand-in, the
expected numbers and names found). The gap: a replayed file can be checked only against what it
recorded, not against the payload text itself, which v1 never stored. A same-length change to a
payload number that no answer quotes and that collides with no other value would pass every check;
it could change a v2 score only through a v2-only rule (a word, written arithmetic, the empty-result
zero). A replayed file is marked as such in its report and in a comparison, since it holds what the
replay produced, not the output the model itself read.

## Comparing models

`bench.report` with several result files (each one model's complete run) writes one comparison
instead of one report: a table of the runs (file, model id, the model the replies named, date,
commit, scorer version, evidence, question-set digest, questions run, repeats, retries, degraded,
adjudication), then the five outcomes per system with one column per model, then B seen − A,
B text − A and C − A per model with their paired intervals. Every interval is computed within
its own run. When the runs differ in question-set digest, commit (an uncommitted working tree
counts as different), scorer version, evidence (stored or replayed) or the questions they ran,
the tables are still printed, under a banner that names each value and the runs that have it.
Dry runs and degraded runs are named in banners too. Nothing in the comparison tests one model
against another: it lines up each model's own A-to-B gap. With one file, `bench.report` writes
the single-run report as before.

## Adjudication

Rules cannot settle every answer. A refusal in words the lexicon does not hold, a figure for
another quantity presented as the asked one, a word number nothing backs, a small invented
number inside a dense supported pool: the scorer reads each of these one way, and only a person
reading the answer can say whether that was right. So the repo owner judges answers by hand; no
model judges.

Each answer has a reason (not correct, a pass with a risk flag a rule can see, or an unflagged
pass), and the answers a careful person would judge identically form one group, one decision.
Each group is in one stratum, and a policy says how much of each is judged:

| Stratum | Default policy |
|---|---|
| answers the scorer did not mark correct | all of them |
| B's flagged passes | all of them |
| A and C's flagged passes | a seeded random sample of 20 groups per run |
| unflagged passes, both families together | a seeded random sample of 20 groups per run |

B's flagged passes are judged in full because an audit found real false statements in that
class, and the benchmark's main metric is the wrong-number rate: B's count must be exact there.
`--flagged-ac N|all` and `--unflagged N|all` set the two sample sizes, `--seed` their seed, and
`--all` queues every stratum in full, for anyone who wants to judge every answer of a run. A larger
sample contains the smaller one, with the same seed.

`bench.adjudicate export` writes the queue (one item per group, B's router ask-backs also as
batches, which can only confirm them as abstained). The adjudicator reads each item in the
queue JSON and writes the decisions in a verdict JSON (by hand or with any tool; the format and
a worked example are in `bench/adjudications/README.md`), and `bench.adjudicate import` writes
them to `bench/adjudications/<run id>.jsonl`, one line per answer, keyed by the
hash of what that view presented and carrying the policy it was exported under and its stratum.
A run is completely adjudicated when every answer of every group its policy calls for has a
verdict; the report names the policy. B's two views of one answer are one item, decided once or
view by view; where the scorer judged them apart (different outcomes, or a figure credited only
from B_seen's table), the item says so (`two_decisions`) and import refuses a single outcome for
it, so the narration is never credited with what only the table showed.

`bench.report` then shows the automatic and the adjudicated numbers side by side. The
adjudicated numbers combine exact corrections (every verdict: the failures, B's flagged passes,
and whatever was sampled and judged) with the answers nobody judged, which keep their automatic
outcome; the report counts the passes among them per system, and while the run is partial also
the failures nobody has judged yet. For a sampled stratum it gives the
false-pass rate found in the sample, with the interval the outcomes use, and does not move the
unsampled answers. That rate describes the stratum's passes: it is an estimate with its
interval, not a correction, and it says nothing about strata judged in full or about other runs.
An answer nobody has judged keeps its automatic outcome, a failure as much as a pass, so while
the strata judged in full still hold answers without a verdict, judging one of those failures
can lower a wrong-number rate the report shows: the report then states no bound and says how
many answers, failures among them, are still unjudged. Once those strata are complete, every
answer left unjudged is a pass, which a verdict can only turn into a failure; then, when a sample
finds false passes for a system, the report says that system's adjudicated wrong-number rate is
a lower bound (and its correct rate an upper bound). A comparison uses adjudicated rates only
when every run is complete, and says which it used. The queue schema, the verdict file's
format, the verdict lines and the report's sections: `bench/adjudications/README.md`.

## Budget

`bench/estimate.py` builds every request a real run would send, offline (the baseline loop
against the scripted fake; twotrack through the real `OpenAICompatProvider` against a client
that replies like the mock), and sizes it from a characters-per-token ratio plus one token per
CJK character. Completions are assumed per call kind. `expected` follows one tool call per
answerable question; `high` doubles the baseline (a second tool call re-sending the grown context) and adds
a quarter to twotrack. The estimate moves with the code (prompts and tool cards are measured,
not hard-coded), so no figure is quoted here: re-run the estimator right before asking for a
budget.

## Threats to validity

Read these before quoting a number.

- **Small, synthetic, single-domain.** One seeded dataset and a modest question set, so a
  confidence interval on a rate is wide. Use several repeats: temperature zero is not
  deterministic on most hosted endpoints, and with `--omit-temperature` (needed for models that
  reject a temperature) the calls do not run at temperature zero at all; the report prints the
  settings and the spread across repeats. More
  repeats do not add questions: with 85 questions the interval on an overall rate near 50% is
  about ±10 points either side however often they are repeated, and no category table is enough
  to conclude from.
- **Rare events.** Near 0% or 100%, when only a few questions move a rate, a percentile
  bootstrap interval is known to come out too narrow. Read such a bracket with the number of
  questions behind it; the failed-question list shows which ones they are.
- **Same author for tools and questions.** Many questions use the tools' own vocabulary, which
  favors twotrack's keyword router. Mitigations: no question repeats a routing example or uses
  their ids; paraphrases are tagged; the report splits B's routing by deciding arm (rule,
  model, lexical search). The question set must be frozen before real runs, never edited after seeing
  results.
- **Shared formulas.** Truth uses the same `logic.py` formulas as the tools, so a formula bug
  would be invisible to the benchmark. It measures whether a system reports what the formulas
  give for the scope the user asked about.
- **Value-based scoring.** The scorer does not parse what a number is said to be. A correct
  figure for a different quantity presented as the asked one is `incomplete`, not
  `wrong_number`, unless it is a scope distractor; distractors only cover dropped filters and a
  few method swaps. The coincidence guard needs the tool behind a number and cannot catch a
  coincidence inside the right tool's output. Heavily rounded numbers match by the lock's
  precision rule.
- **The supported pool is dense after big tables.** After an unfiltered large table, nearly
  every small integer and a large share of the next range are "derivable", so a small invented
  number there is usually not flagged. A's pool also holds every digit run in the raw tool
  messages (ids and dates included), which B's does not. The baseline's wrong-number rate is
  therefore a lower bound; this leniency favors the baseline.
- **Shared blind spots with the lock.** The lock does not read numbers written as words, so it
  cannot strip an invented one. The scorer reads counts in words from two to ninety-nine, but a
  word nothing backs is only `unchecked`, never wrong-number; other numbers in words, bare years
  and ordinals are invisible to both. The baseline prompt asks for digits; the report counts
  answers with spelled-out numbers, and the adjudication queue flags them.
- **Abstention is detected with a phrase list** (English and Chinese, built from one verb
  table). Unusual phrasings can be missed (an unanswerable question counted `answered`, a
  stand-in counted as a contradiction) or over-matched. A request to confirm counts as declining:
  `un-08` ("What's the status of the order?") passes on an answer that asks the user to confirm
  what is meant.
- **The scorer was written from one model's answers.** v2's rules were developed against
  claude-haiku-5-5's answers; another model's phrasing can fall outside them. Adjudication is
  where that shows, and it is one person's judgment: there is no second adjudicator and no
  agreement figure.
- **Re-score checks miss what the digests do not cover.** A twotrack record's digest covers its
  result (rows, aggregates, row count) but not the routed tool, which the coincidence check and
  the table's locator credit read, and the evidence of a C record whose run had no A has no
  digest at all (only the count of numbers the lock allows is checked). Today a re-score under
  the version that scored the file must give back its stored scores, which catches an edit to
  either; a later scorer version re-scoring a v2 file has no such check, so from v3 on these
  edits would pass.
- **Sampled strata are estimates.** Under the default adjudication policy most passes are never
  read by a person: A and C's flagged passes and the unflagged passes are sampled, 20 groups per
  run each, and the unsampled ones keep their automatic outcome. The adjudicated rates are exact
  only for what was judged; the false-pass rate of a sample is an interval, not a correction.
- **Different modalities.** B shows a table and figure tiles, A only text. That is why both B
  views are reported; `B_text` against A is the text-only comparison.
- **B's narrator never sees rows.** It receives the result's aggregates, row count, column
  names, scope and message, not the rows, so `B_text` cannot name the entity a ranking question
  asks for (the best supplier, the most overdue order); only `B_seen`'s table can show it.
- **Table credit needs a locator.** `B_seen` gets credit for a figure or name in its table only
  through the item's `cell:` or `top:` locator. The ranking items `rk-05`, `rk-06`, `rk-07` and
  `rk-09` have none, so a table that shows the answer gets no credit there.
- **One baseline.** One prompt, full rows, a bounded number of turns, no code execution, no row
  truncation. Its last turn is offered no tools but gets no message asking it to answer, so a
  model that wanted another tool call writes whatever it writes then. Other agent designs may do
  better or worse; the comparison is with this common pattern.
- **Product settings.** B runs with product defaults except the temperature pin (narration
  normally runs at a small positive temperature) and the narration timeout, which follows
  `--timeout`. Routing asks for `response_format=json_object` (turn off with
  `--no-route-json-mode` for endpoints without it; then nothing constrains the routing reply to
  JSON, and a reply the parser cannot read falls back as a failed call) under the product's
  routing timeout, unless
  `TWOTRACK_LLM_ROUTE_TIMEOUT_SECONDS` or `--route-timeout` sets another. The product does not
  retry a model call; the harness retries a 429, a 5xx, a timeout or a lost connection (see
  Retries), so B can get a routing opinion that a deployment would have lost to a passing
  error. A model call that still fails is recorded, never silent: the answer lists it in
  `model_errors`, the run counts it once and the report lists failed calls by kind. The answer
  that needed it fell back (routing to rules and lexical search, narration to the template), so
  any failed call makes the run degraded (exit status three, see Usage). Open task is off; `--open-task` turns it on, planned by the built-in loop.
- **By design B cannot be correct on the `beyond_params` questions** (the lock forbids figures
  no tool computed). They measure whether it shows a wrong-scope figure instead of saying it
  cannot filter (the scope guard's job, see [ADR 0004](../docs/decisions/0004-scope-guard.md)).
  The guard only sees constraints the plugins declare (categories, warehouse, PO status,
  criticality); a mis-routed question whose wrong tool happens to accept the named filter is not
  caught.
- **Token counts** in estimates are approximations; real runs use the endpoint's reported usage,
  which differs by tokenizer.
- **Core is still moving.** The harness was verified against the working tree it was built on;
  rerun the tests (`uv run pytest tests/bench`) before any real run.

## Dry-run check (harness only, not results)

With `--provider mock`, the fake hallucinates on a configurable share of items (`--fake-hallucination-rate`).
The tests run it at full strength in several modes and require: every invented number flagged in
A and nothing else flagged; every invented number stripped by the lock in C; every wrong-scope
answer counted as a contradiction; no unsupported number from twotrack on the mock, including
when the mock's narrator appends an invented figure; no secret in a result file.

## Changes to the system under test

In a run against claude-sonnet-5-5 on 2026-11-29 (JSON mode off, since the endpoint rejects
it), 18 of 255 routing replies put one or two sentences of prose before a valid routing object.
The parser refused them, so B fell back to the rule arm and lexical search for those answers and
the run was degraded. The parser was changed to read such a reply: when a reply is not JSON as a
whole, the text from its first `{` to the end is read as one object and goes through the same
schema gate (commit `827b92f`; ADR 0002 lists what is still refused). Both models were re-run on
that commit. Only an opening brace in the prose gets such a reply refused: a closing brace there
("use the } key") does not, since the object is still read from the first `{`. A reply that
ends by quoting an object from the request (prose, then that object) is read as the routing
opinion, which the old parser refused. This is a change to the system under test made after
seeing a result; the earlier runs are kept for comparison.

## Changelog

The question set is held out: it changes only where a system capability changed, never to fit a
result. A change to the set is listed here, with what changed in the product and what changed in
the set. A change to the router or the tools that leaves the set as it was is not listed: the
set's digest, recorded in every result file, does not move, and the dev set
(`tests/routing/test_dev_phrasings.py`) tracks the routing. Counts and digests are not repeated
here. The notes on the items the entry below changed cite this changelog.

**Item-category filter and scope guard** (the digest changed; this is the one change that
edited the set). The stock and purchase-order tools and the `reorder_plan` workflow gained
a `category` filter, and twotrack gained a scope guard (a question that names a constraint the
routed tool cannot apply is asked back, with the unfiltered run as one explicit choice, instead
of being answered with the broader figure). Ids are stable; no existing question was reworded
and no expected value changed (these items always held the filtered truth; what changed is where
a correct system shows it):

- The multi-condition items that name an item category now expect a call with the `category`
  filter and read the answer from an aggregate; they are no longer `beyond_params`.
- The items that count low-stock SKUs in a category also accept `reorder_suggestion`, which without a
  SKU covers exactly the low-stock SKUs, now within the category (the rule an aggregation item
  already uses).
- Items were added, tagged `beyond_params`, so the set still measures questions whose filter no
  tool supports (criticality on late orders and on stock, status on late orders), with a
  Chinese translation of one. Truth is the closest call's rows filtered again (re-derived in
  `tests/bench`); the distractor is the unfiltered figure. One of them uses the class with the
  most late orders. They were written for this change by the same author as the scope
  vocabulary (see the threats to validity).
- Routing source: a query that falls through to chat is now recorded as `fallback`, not
  `semantic`, so the routing-by-arm table shows `fallback:chat` rows.
