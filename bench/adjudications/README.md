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
#   --sample N   unflagged pass groups drawn per run (default 40); --seed S (default 2911)
#   --dir DIR    verdict directory read to mark items already decided (default this one)

# the decisions the click-through page handed back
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

## What is queued, and how one decision covers several answers

- **failure**: every answer the automatic scorer did not mark correct.
- **flagged**: every pass with a risk flag: `lock_changed` (the lock removed numbers from C's
  text or B's narration), `words` (a number written in words that is not an echo), `zero` (on
  an answerable question, the text states a zero or a negated count: no, none, zero, 没有, 零;
  a zero figure tile alone does not count), `hedge` (abstention language in an answer that
  states a figure), `table_credit` (an expected figure or name found only in B's table),
  `derived` (a supported number that no output states: derived by the scorer's pool or by
  arithmetic the answer writes out), `turn_limit` (the baseline ran out of turns).
- **companion**: an unflagged pass in the same group as a failure or flagged pass.
- **sample**: the groups whose every answer is an unflagged pass and that hold no queued answer
  are shuffled with a seeded generator (seed and run id); the first N are drawn. A larger N
  contains the smaller one. The report's false-pass estimate reads these answers only.

A **group** is the answers of one run, one question and one family whose presented answer,
evidence and automatic score are identical: A and C (C is A's text after the lock, so they
group when the lock changed nothing), repeats with the same answer, and both B views of one
answer (`B_seen`: narration, figure tiles and table; `B_text`: the narration). Each group is one
**item**. B's router ask-backs (every answer `abstained`, `abstention_kind` confirm, scope or
which_report) are also offered as **batches**, one per kind across the runs of the queue, when
a kind has two or more items.

## Queue (`bench-adjudication-queue/1`)

```text
schema, queue_id (depends on the runs, the sample and the items, not on the time),
created_at, scorer_version, question_set_digest,
sample {size, seed, unit}, legend {outcomes, views, families, flags, reasons, decisions},
verdict_format (the input format below, as an example),
runs[]   {run_id, file, provider, model, started_at, scorer_version, evidence (recorded |
          replayed), degraded, failed_calls, dry_run, answers, sample_seed, sample_size}
counts   {runs: {<run id>: {AC | B: {answers: {<reason>: n}, items, decisions: {failure |
          flagged | sample: n}, batched_items, pending_items}}}, items, batches, answers,
          decisions (items outside batches + batches), pending_decisions}
batches[] {id ("ask-back/<kind>"), kind, label, items [item ids], answers, auto_outcome,
          allowed_verdicts, done}
items[]  (ordered by run, then failure, flagged, sample, then A/C before B, then question)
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
  reasons, primary (failure > flagged > sample: what the decision is counted under)
  copies[]      {view, repeat, answer_hash, auto_outcome, reason, flags, call_failed}: the
                answers one decision on this item sets
  allowed_verdicts   answerable: correct, wrong_number, abstained, incomplete;
                     unanswerable: correct, wrong_number, answered
  split         true for a B item: the two views may be judged apart
  batch         the batch id, or null
  evidence, run_degraded, dry_run
  done          every answer already has a verdict with the same hash (read from --dir)
```

## Verdicts the page hands back (`bench-verdicts/1`)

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
empty or left out, so a session can stop halfway and send what it decided. `outcome` sets every
answer of the item; `outcome_seen` and `outcome_text` (both, and only on a `split` item) set
the two B views apart. An outcome must be one of the item's `allowed_verdicts`. A batch decision
sets the items of the batch that this submission does not decide on its own, and never replaces
a verdict already in the file. Unknown keys, unknown ids or batches, an item or batch decided
twice, and a missing or malformed adjudicator or date are errors; nothing is written then.

## Verdict lines (`bench-verdict/1`)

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
scorer_version, evidence, run_degraded, dry_run, sample_seed, sample_size
```

Importing again what is already there changes nothing. A different outcome or note for an
answer that has a verdict is an error unless `--replace`. The report ignores, and counts in a
warning, a line whose answer hash no longer matches the result file, a line for an answer the
file does not hold, and a line whose outcome no answer to that question can have.

## In the report

With a verdict file: a coverage line (failures, flagged, sampled and companion answers judged,
out of how many; how many answers keep their automatic outcome), the five outcomes automatic and
adjudicated side by side (same intervals), a movement table (automatic to adjudicated outcome
per view), the false-pass estimate from the sampled answers with its interval, and the
differences against A on the adjudicated outcomes. Unjudged answers keep their automatic outcome
in the adjudicated rows. Without one, one line says so. The header line `Adjudication:` reads
none, partial (judged of queued answers) or complete. A comparison of several runs has an
Adjudication column and uses adjudicated rates only when every run is complete, and says which
it used.
