# Adjudications

This directory holds the verdicts the repo owner gives by hand, one file per run:
`<run id>.jsonl`, one line per answer (view, question, repeat). Nothing else is committed here:
queues are derived from result files, which are git-ignored, so keep them out of git too.

The run id is `<started_at, as YYYYMMDDTHHMMSS>-<provider>-<model>`
(`bench.verdicts.run_id`); a file re-scored by `bench.rescore` keeps its run's id, so its
verdicts still apply.

## Commands

```bash
# the queue for one run, or several (each run is grouped and sampled on its own)
uv run python -m bench.adjudicate export bench/results/<file>.json [more.json] --out <queue.json>
#   --flagged-ac N|all  groups of A and C's flagged passes drawn per run (default 20)
#   --unflagged N|all   groups of unflagged passes drawn per run, both families (default 20)
#   --all               every stratum in full: every answer of every run
#   --seed S            seed of the samples (default 2911)
#   --dir DIR           verdict directory read to mark items already decided (default this one)

# the decisions you wrote in a verdict file (format and worked example below)
uv run python -m bench.adjudicate import <verdicts.json> --queue <queue.json>
#   --dir DIR    where to write (default this directory); --replace  replace differing verdicts

# the report then shows the adjudicated numbers beside the automatic ones
uv run python -m bench.report bench/results/<file>.json [--adjudications DIR]
```

Export refuses a file that stores no evidence, was scored by another scorer version, is on
another question set, or whose stored scores its evidence does not give back; in each case
`python -m bench.rescore <file>` writes a file it takes. Degraded runs (a model call failed and
the system fell back), dry runs and runs whose evidence was replayed are exported and marked:
`runs[].degraded`, `runs[].dry_run`, `runs[].evidence`, on every item `run_degraded`,
`dry_run` and `evidence`, and on each answer whose own call failed `call_failed` (also a flag).
The report of a degraded or dry run carries its banner whatever the verdicts say.

## What is queued: strata and the policy

A **group** is the answers of one run, one question and one family whose presented answer,
evidence and automatic score are identical: A and C (C is A's text after the lock, so they
group when the lock changed nothing), repeats with the same answer, and both B views of one
answer (`B_seen`: narration, figure tiles and table; `B_text`: the narration). Each group is one
decision, one **item** of the queue.

Each answer has a **reason**:

- **failure**: the automatic scorer did not mark it correct.
- **flagged**: a pass with a risk flag: `lock_changed` (the lock removed numbers from C's
  text or B's narration), `words` (a number written in words that is not an echo), `zero` (on
  an answerable question, the text states a zero or a negated count: no, none, zero, 没有, 零;
  a zero figure tile alone does not count), `empty_zero` (on an unanswerable question, a zero
  in the text or a figure tile that the scorer did not count as a claim because every result of
  the run was empty: the answer passes as declining by that rule, which cannot tell "no such
  order" from a confident "0 returned orders"), `hedge` (abstention language in an answer that
  states a figure), `table_credit` (an expected figure or name found only in B's table),
  `derived` (a supported number that no output states: derived by the scorer's pool or by
  arithmetic the answer writes out), `turn_limit` (the baseline ran out of turns).
- **companion**: an unflagged pass in the same group as a failure or flagged pass; the
  group's decision judges it too.
- **unflagged**: an unflagged pass in a group of unflagged passes.

Each group is in exactly one **stratum**, the first that applies:

| Stratum | Groups | Default policy |
|---|---|---|
| `failure` | with an answer the scorer did not mark correct | all |
| `flagged_b` | B groups of passes, one of them flagged | all |
| `flagged_ac` | A and C groups of passes, one of them flagged | 20 groups per run, seeded |
| `unflagged` | every answer an unflagged pass, both families together | 20 groups per run, seeded |

The **policy** sets the two sampled sizes (a number of groups, or `all`) and the seed; failures
and B's flagged passes are judged in full under every policy. B's flagged passes are judged in
full because an audit found real false statements in that class and the benchmark's main
metric is the wrong-number rate. `--all` queues every stratum in full, for anyone who wants to
judge every answer of a run.

A **sample**, per run and per sampled stratum: the stratum's group ids are sorted, shuffled with
`random.Random("<seed>/<run id>/<stratum>")`, and the first N are drawn. A larger N contains the
smaller one; the other stratum's size and the other runs of the export do not change it. Every
answer of a drawn group is judged.

B's router ask-backs (every answer `abstained`, `abstention_kind` confirm, scope or
which_report, no figure stated and no table credit; all in the `failure` stratum) are also
offered as **batches**, one per kind across the runs of the queue, when a kind has two or more
items. An ask-back states no figure, so it cannot be correct (every expected figure shown),
wrong-number or incomplete: a batch decision can only confirm its items as `abstained`. An item
that deserves another verdict is decided on its own, which leaves it out of the batch.

## Queue (`bench-adjudication-queue/3`)

```text
schema, queue_id (depends on the runs, the policy and the items, not on the time),
created_at, scorer_version, question_set_digest,
policy   {name (default | all | custom), seed, strata {failure | flagged_b | flagged_ac |
          unflagged: "all" | N}, labels {<stratum>: text}, unit, method}
legend   {outcomes, views, families, flags, reasons, strata (<stratum>: which groups),
          decisions, two_decisions}
verdict_format (the input format below, as an example),
runs[]   {run_id, file, provider, model, started_at, scorer_version, evidence (recorded |
          replayed), degraded, failed_calls, dry_run, answers,
          strata {<stratum>: {selection (all | sample), sample_size (N, null when all),
                  groups, answers (the stratum's size in this run), drawn, drawn_answers
                  (what the policy calls for)}}}
counts   {runs: {<run id>: {AC | B: {answers: {<reason>: n}, items, decisions: {<stratum>:
          n}, batched_items, pending_items}}}, items, batches, answers,
          decisions (items outside batches + batches), pending_decisions}
batches[] {id ("ask-back/<kind>"), kind, label, items [item ids], answers, auto_outcome,
          allowed_verdicts (["abstained"]: the one outcome a batch can give), done}
items[]  (ordered by run, then stratum as listed above, then A/C before B, then question)
  id            "<run id>/<question id>/<AC | B>/<16 hex>"
  run_id, family, views (the views it covers), item_id, category, lang, answerable, tags
  question      the question as asked
  truth         plain words: the expected figures and names and the expected report, or
                "Unanswerable: ..." with why
  expected[] {name, value, tol}, expected_text[] {name, alternatives[]}, expected_tool,
  expected_params
  answer        {text} exactly as the view presents it; for B also figures {name: value}
                (B_seen's tiles), table, row_count. B_text is the text alone.
  table         {columns[], rows [{index, cells {column: value}}], listed, total, cap}: the
                first 50 rows, then up to 10 later rows holding a number or name the answer
                states; total is the rows shown to the user, row_count the rows matched
  automatic[]   one per distinct score ({views: ["A", "C"]} for a group, one each for B_seen
                and B_text): {views, outcome, reason (plain words, starting with the outcome),
                numbers [{text, value, source, role, form, basis, distractor_of, claim}],
                expected_found[], text_found[], table_credit, abstention_kind}
  tool_outputs  A/C: {kind, calls [{tool, status, arguments, payload_chars, result {scope,
                message, aggregates, row_count}, table (first 20 rows, then up to 10 later
                rows the answer names) | text (first 2,000 characters), truncated}], cap}
                B: {kind, decision {kind, target, params, source, confidence,
                clarify_options, scope_guard}, tool, data_scope, figures, row_count,
                rows_shown, answer_source, narrative_stripped, result_ran}
  flags         every flag any of its answers carries
  reasons       the reasons its answers have
  stratum, selection   the group's stratum, and whether the policy judges it in full (all)
                or this item was drawn in its sample (sample)
  copies[]      {view, repeat, answer_hash, auto_outcome, reason, flags, call_failed}: the
                answers one decision on this item sets
  allowed_verdicts   answerable: correct, wrong_number, abstained, incomplete;
                     unanswerable: correct, wrong_number, answered
  split         true for a B item: the two views may be judged apart
  two_decisions true for a B item whose two views the scorer judged apart: their automatic
                outcomes differ, or a figure or name was credited only from B_seen's table
                (`table_credit`). It takes outcome_seen and outcome_text; a single outcome
                for it is refused, since it would give the narration what only the table
                showed, or take from B_seen what its table did show
  batch         the batch id, or null
  evidence, run_degraded, dry_run
  done          every answer already has a verdict with the same hash (read from --dir)
```

## The verdict file (`bench-verdicts/1`)

The adjudicator reads items in the queue JSON and writes the decisions in a verdict file, by
hand or with any tool; `bench.adjudicate import` checks it against the queue and writes the
verdict lines.

```json
{
  "schema": "bench-verdicts/1",
  "queue_id": "<the queue's queue_id>",
  "adjudicator": "<name>",
  "date": "2026-11-30",
  "verdicts": [
    {"id": "<item id>", "outcome": "wrong_number", "note": "free text, optional"},
    {"id": "<B item id>", "outcome_seen": "correct", "outcome_text": "abstained",
     "note": "the table shows it, the narration does not"}
  ],
  "batches": [
    {"batch": "ask-back/which_report", "outcome": "abstained", "note": "confirm all"}
  ]
}
```

`schema`, `queue_id`, `adjudicator` and `date` are required; `verdicts` and `batches` may be
empty or left out, so an adjudicator can stop halfway and import what is decided. `outcome`
sets every answer of the item; `outcome_seen` and `outcome_text` (both, and only on a `split`
item) set the two B views apart. An item with `two_decisions` true takes only `outcome_seen` and
`outcome_text`: `outcome` on it is an error. An outcome must be one of the item's
`allowed_verdicts`; a batch takes only `abstained`. The import reads only a queue of the current
schema; an older queue is refused, to be exported again. A batch decision sets the items of the
batch that this file does not decide on its own, and never replaces a verdict already in the
verdict lines. Unknown keys, unknown ids or batches, an item or batch decided twice, and a
missing or malformed adjudicator or date are errors; nothing is written then.

### Writing one by hand

```bash
uv run python -m bench.adjudicate export bench/results/<file>.json --out queue.json

# the queue id, then one line per item still to decide: its id, whether it needs a decision
# per view, and what the scorer said
uv run python - <<'PY'
import json
queue = json.load(open("queue.json", encoding="utf-8"))
print(queue["queue_id"])
for item in queue["items"]:
    if not item["done"] and not item["batch"]:
        automatic = "; ".join(f"{'+'.join(a['views'])} {a['outcome']}" for a in item["automatic"])
        print(item["id"], "two decisions" if item["two_decisions"] else "one decision", automatic)
PY
```

Read an item's `question`, `truth`, `answer` (with its `table` for B), `automatic` and
`tool_outputs` in the queue, decide, and add a line for it under `verdicts` in `verdicts.json`,
with the queue id printed above:

```json
{"schema": "bench-verdicts/1", "queue_id": "<queue id>", "adjudicator": "owner",
 "date": "2026-11-30",
 "verdicts": [
   {"id": "<id of an A/C item>", "outcome": "wrong_number", "note": "12 is in no output"},
   {"id": "<id of a B item with two decisions>", "outcome_seen": "correct",
    "outcome_text": "abstained", "note": "only the table names the supplier"}
 ]}
```

```bash
uv run python -m bench.adjudicate import verdicts.json --queue queue.json
```

The import prints what it added and how many items still have an answer without a verdict;
exporting the queue again with the same command marks what is decided `done`.

## Verdict lines (`bench-verdict/2`)

One JSON object per line, sorted by view, question and repeat:

```text
schema, run_id, view, item_id, repeat, answer_hash   the key: the hash is of exactly what that
                                                     view presented (text; for B_seen also the
                                                     figures, the rows and the row count)
outcome, note, adjudicator, date                     the verdict
decision      single (one answer) | group (one decision on several identical answers) | batch
covered       how many answers that decision set
auto_outcome, reason, flags, call_failed             the answer as the queue had it
queue_id, queue_item, batch                          where the decision was made
scorer_version, evidence, run_degraded, dry_run
stratum, selection                                   the group's stratum; all | sample
sample_size, stratum_size, sample_seed               the stratum's sample size (null when all),
                                                     its size in groups in that run, the seed
policy        {name, seed, strata {<stratum>: "all" | N}}: the policy the queue was exported
              under, so the report can rebuild the selection
```

Importing again what is already there changes nothing. A different outcome or note for an
answer that has a verdict is an error unless `--replace`. The report ignores, and counts in a
warning, a line whose answer hash no longer matches the result file, a line for an answer the
file does not hold, a line whose outcome no answer to that question can have, a line that cannot
be read at all (named by file and line), and the earlier of two lines for one answer.

Import writes each file whole: the new file is written beside the old one and renamed over it,
so no reader sees a half-written file. An import that touches several runs renames their files
only once every one is written, and if a rename fails, the files already replaced get their old
contents back: it writes all of its files or none. (A process killed between two renames leaves
each file whole, the old or the new; importing the same decisions again completes the rest.)

A line that cannot be read (not JSON; a missing field, a view, repeat or text field of the wrong
kind; a malformed policy) never stops a command with a traceback: the report ignores it and
names its file and line in the warning, export treats its answer as undecided, and import
refuses, naming the file and line, until the line is fixed or removed, since rewriting the file
would drop it.

A file holds one line per answer, and import never writes two. When a hand edit leaves two
lines for one answer, the report uses the later one and counts the earlier one in its warning,
and the next import keeps only the later one and says how many it dropped (`duplicate
dropped`).

## In the report

With a verdict file the report rebuilds the selection under the widest policy the lines were
exported under (the seed most lines carry; per sampled stratum the largest size, `all` beating
any number) and shows:

- the policy, and per stratum how it is judged (in full, or a sample of N groups with the
  seed), the groups and answers it calls for out of the stratum's size, and the answers judged;
- the five outcomes automatic and adjudicated side by side (same intervals), with the passes
  nobody judged per system, and one sentence saying that the adjudicated rows combine exact
  corrections with the answers nobody judged, which keep their automatic outcome (the passes,
  and while the run is partial, the failures not judged yet: it gives their number);
- while a stratum judged in full still holds answers without a verdict, a line saying so and
  that no adjudicated rate is a bound: a failure nobody has judged keeps its automatic outcome,
  and judging it can lower a wrong-number rate shown;
- per system with passes nobody judged, what the samples found; only once every stratum judged
  in full is complete (every answer left unjudged is then a pass, which a verdict can only turn
  into a failure), and when the samples found a false pass, that its adjudicated wrong-number
  rate is a lower bound (and its correct rate an upper bound);
- a movement table (automatic to adjudicated outcome per view);
- false passes by stratum and system: a count for a stratum judged in full, the rate in the
  sample with its interval for a sampled one, and how the sample is drawn;
- the differences against A on the adjudicated outcomes.

A sampled stratum's rate is not applied to its unsampled answers: they keep their automatic
outcome. Without a verdict file one line says so. The header line `Adjudication:` reads none,
partial (judged of called-for answers) or complete, and names the policy. A run is complete when
every answer of every group the policy calls for holds a valid verdict. A comparison of several
runs has an Adjudication column, uses adjudicated rates only when every run is complete, and says
which it used and under which policy.
