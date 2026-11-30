# Wrong-number benchmark on Claude Haiku 5.5 and Sonnet 5.5 (2026-11-29)

Every number on this page comes from the automatic scorer. Nobody adjudicated these runs. The
wrong-number row is not evidence that twotrack states fewer false things than the baseline: when
the first run's answers were read against the tool outputs, the comparison went the other way. Read [What the scorer cannot see](#what-the-scorer-cannot-see) before you quote that row.

## What ran

- **Questions**: 85 questions about a synthetic purchasing dataset (seed 42, set digest
  `cb03d055e4735c33`), 16 of them in Chinese, each asked 3 times: 255 answers per system.
- **Systems**: A is a standard tool-calling agent with the same model, tools and data. C is A's
  final text after the numeric lock removes numbers no tool output backs. B is twotrack's
  fixed-flow track: a rule arm, the model and lexical search pick a report, code computes it, and
  the model writes the narration. B is scored twice, on what the user sees (narration, figure
  tiles and table) and on the narration alone. [Systems under test](../../bench/README.md#systems-under-test)
  has the details.
- **Models**: `claude-haiku-5-5` and `claude-sonnet-5-5` through the Anthropic API's
  OpenAI-compatible endpoint, at commit `827b92f`, scorer v2. Temperature was omitted from the
  requests, so no call ran at temperature 0. Routing replies were not in JSON mode, since the
  endpoint rejects it. Neither run had a failed call or a retry.
- **Not covered**: exploration. The open-task route was off and the Pi worker was not started, so
  this page says nothing about exploration on a real model.
- **Raw results**: the release [`bench-2026-11-29`](https://github.com/wangxuzhou666-arch/Agent2B/releases/tag/bench-2026-11-29)
  has every result file this page cites. [Reproduce](#reproduce) shows how to render them.

## Results

Automatic scoring, 255 answers per cell, 95% intervals from a cluster bootstrap over the 85
questions.

| System | Correct, Haiku | Correct, Sonnet | Wrong-number, Haiku | Wrong-number, Sonnet | Abstained, Haiku | Abstained, Sonnet |
|---|---:|---:|---:|---:|---:|---:|
| A baseline agent | 91.0% [84–96] | 94.1% [89–98] | 6.7% [2–13] | 3.9% [1–8] | 2.4% | 2.0% |
| C baseline + numeric lock | 95.3% [91–99] | 94.1% [89–98] | 0.0% | 0.4% | 3.9% | 3.9% |
| B twotrack, what the user sees | 79.6% [71–87] | 78.4% [69–86] | 0.0% | 0.0% | 18.8% [11–27] | 21.6% [14–31] |
| B twotrack, narration only | 70.2% [60–79] | 69.4% [60–79] | 0.0% | 0.0% | 27.1% [18–36] | 29.0% [20–38] |

Each answer has exactly one of five outcomes. The two not shown, Incomplete and Answered, are at
most 2.7% in any cell. Paired against A on the same questions, B's correct rate (what the user
sees) is 11.4 points lower with Haiku [−21.2, −2.7] and 15.7 lower with Sonnet [−24.3, −7.8], and
its abstention rate is 16.5 [+9.8, +24.7] and 19.6 [+12.2, +28.2] points higher.

B sent about 40% of A's prompt tokens: 1.04 million against 2.54 million with Haiku, and 1.04
million against 2.57 million with Sonnet. A puts every tool result into the conversation; B's
narrator receives only the computed totals.

## What the numbers say

**B answers fewer questions, and almost all of the gap is asking back.** Counted on B's answers to
answerable questions (what the user sees):

| Why B gave no figure | Haiku | Sonnet |
|---|---:|---:|
| asked the user to choose between two or more reports | 23 | 25 |
| scope guard: the report cannot apply a filter the question names | 12 | 12 |
| offered one report to run with one click | 7 | 6 |
| a report ran, but the answer lacks the figure | 6 | 9 |
| no report ran | 0 | 3 |

The first three happen before any code runs. twotrack asks back when it is not sure which report
answers a question, or when the report cannot apply a filter the question names, and the
benchmark scores an ask-back as no answer. That trade pays off only if running the wrong report
costs the user more than one more question does. This benchmark measures the cost side only.

**The narration alone is weaker than what the user sees.** The narrator gets totals, not rows, so
it cannot name the supplier or the order a ranking question asks for. With Haiku, B's narration
answered none of the 11 ranking questions. The name is in the table the user sees, and the
narration does not say it.

**A numeric lock on the baseline costs no correct answers here.** C was correct as often as A, or
more often, on both models. Its automatic wrong-number rate is 0.0% and 0.4%, with the same caveat
as every wrong-number figure on this page.

## What the scorer cannot see

The scorer checks numbers. Each number in an answer has to be an expected figure or derivable from
that run's tool outputs, and it must not be a figure of the wrong scope standing in for the one
asked. Whether a sentence around a correct number is true, the scorer does not check.

The first real run (`claude-haiku-5-5`, commit `a5502f8`, scorer v1) was audited answer by
answer. Every tool output was rebuilt from the seeded data, and the rebuild matched all 1,020
stored records. Every failed answer was read against those outputs, and so were the subsets of
passes most likely to hide a false statement. Counts out of 255 answers, automatic against the
audit:

| View | Correct | Wrong-number |
|---|---|---|
| A baseline agent | 214 → 240 | 21 → 1 |
| C baseline + numeric lock | 223 → 239 | 1 → 1 |
| B, what the user sees | 202 → 196 | 0 → 8 |
| B, narration only | 175 → 172 | 0 → 8 |

The scorer was wrong in two ways.

**It failed correct baseline answers.** It read only digits, so "Four of SUP-012's orders are past
their ETA" got no credit, and that happened 15 times. Answers that gave the expected figure and
then worked out another one from the tool outputs, such as 0.64 × 1,060 = 678.4, were scored as
wrong numbers, 11 times. Scorer v2 reads a count
written as a word and credits arithmetic that the answer writes out on stated operands.
Re-scoring the first run with v2 moved 37 of its 1,020 outcomes to correct, 16 of them A's.

**It passed false statements from twotrack.** When a report is filtered to one status, the counts
for every other status are zero by construction. The narrator received those zeros and stated
them as facts about all the orders: "No orders are currently in draft, open, received, or cancelled
status", about data that holds 28 open, 8 draft, 23 cancelled and 216 received orders. Every
number in such a sentence is backed by a tool output, so no number check can catch it. The audit
found 7 clear cases in each view and 4 more that the context might excuse. An eighth answer gave
the top-rated supplier's lead time (24 days) as the shortest lead time of all suppliers, which is
3 days. A made no statement of this kind. Scorer v2 does not catch these either. The defect is in
what twotrack hands its narrator, and it is not fixed yet.

The two runs on this page were scored with v2 and were not read this way. Their wrong-number row
has fewer errors of the first kind and the same blind spot for the second.

## One change made after seeing a result

In the first Sonnet run (commit `da94268`), 18 of 255 routing replies put a sentence or two of
prose before a valid routing object. The parser accepted only a reply that was JSON as a whole,
so B fell back to the rule arm and lexical search, and the harness marked the run degraded. Commit
`827b92f` makes the parser read the object after the prose. [Changes to the system under
test](../../bench/README.md#changes-to-the-system-under-test) says what it still refuses. Both
models were re-run on that commit, and the degraded run is kept in the release. With Sonnet, B's
correct answers went from 195 to 200 of 255 and its abstentions from 60 to 55. Nothing else in the
systems, prompts or questions changed.

## Limits

- One set of 85 questions, written by the author of the system under test. Keyword routing gains
  from questions phrased in the tools' own words.
- Scorer v2 was written after reading one model's answers.
- No adjudication. A sampled human check of the passes would put a bound on the false passes,
  and none was done.
- No call ran at temperature 0.
- Four ranking questions (rk-05, rk-06, rk-07, rk-09) have no table locator, so B gets no credit
  for an answer that is visible in its table.
- On un-08, B passes with "Please confirm before this runs.", which offers to run a report
  without asking which order is meant.
- Nothing here compares one model with the other.

The full list is in [Threats to validity](../../bench/README.md#threats-to-validity).

## Reproduce

Download the result files from the release into `bench/results/`. Rendering and re-scoring are
offline and make no model call:

```bash
uv run python -m bench.report \
    bench/results/2026-11-29-claude-haiku-5-5-r3.827b92f.json \
    bench/results/2026-11-29-claude-sonnet-5-5-r3.827b92f.json
uv run python -m bench.report bench/results/2026-11-29-claude-haiku-5-5-r3.827b92f.json   # one run in full
uv run python -m bench.rescore bench/results/2026-11-29-claude-haiku-5-5-r3.json        # the first run under the current scorer
```

| File in the release | Run |
|---|---|
| `2026-11-29-claude-haiku-5-5-r3.827b92f.json` | Haiku, commit `827b92f`, scorer v2: the results above |
| `2026-11-29-claude-sonnet-5-5-r3.827b92f.json` | Sonnet, commit `827b92f`, scorer v2: the results above |
| `2026-11-29-claude-sonnet-5-5-r3.scorer2.json` | Sonnet before the parser change, commit `da94268`, degraded |
| `2026-11-29-claude-haiku-5-5-r3.json` | the first run, commit `a5502f8`, scorer v1: the audited one |

Running the benchmark again needs an API key and makes model calls. See [Running against
Claude](../../bench/README.md#running-against-claude).
